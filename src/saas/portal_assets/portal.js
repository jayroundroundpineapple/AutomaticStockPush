(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);

  const state = {
    adminToken: sessionStorage.getItem("ap_admin_token") || "",
    activeTab: "overview",
    codeFilter: "all",
    overview: null,
    pages: { codes: 1, users: 1 },
    pageRequests: { codes: 0, users: 0 },
    drawerRequest: 0,
    stocks: [],

    radar: null,
    drawerUser: null,
    drawerWatchlists: [],
  };

  const MIGRATION_SQL =
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS note TEXT NOT NULL DEFAULT '';\n" +
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS us_dca_enabled INTEGER NOT NULL DEFAULT 0;\n" +
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS vol_monitor_enabled INTEGER NOT NULL DEFAULT 0;\n" +
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS policy_alert_enabled INTEGER NOT NULL DEFAULT 0;\n" +
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS ai_analysis_enabled INTEGER NOT NULL DEFAULT 0;\n" +
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS dca_targets TEXT NOT NULL DEFAULT '';\n" +
    "ALTER TABLE redeem_codes ADD COLUMN IF NOT EXISTS note TEXT NOT NULL DEFAULT '';";

  function toast(msg, type = "ok") {
    const box = $("toastContainer");
    const el = document.createElement("div");
    el.className = `toast toast-${type}`;
    el.textContent = msg;
    box.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.2s";
      setTimeout(() => el.remove(), 220);
    }, 3200);
  }

  async function withBtn(btn, loadingText, fn) {
    if (!btn) return fn();
    const orig = btn.textContent;
    btn.disabled = true;
    btn.classList.add("is-loading");
    if (loadingText) btn.textContent = loadingText;
    try {
      return await fn();
    } finally {
      btn.disabled = false;
      btn.classList.remove("is-loading");
      btn.textContent = orig;
    }
  }

  async function api(path, body = {}) {
    const res = await fetch(path, {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
        Authorization: `Bearer ${state.adminToken}`,
      },
      body: JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      if (res.status === 401) {
        lockAdmin();
      }
      throw new Error(data.error || `请求失败 (${res.status})`);
    }
    return data;
  }

  function esc(val) {
    return String(val ?? "").replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    }[ch]));
  }

  function fmtDate(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return iso;
    return d.toLocaleString("zh-CN", { hour12: false });
  }

  function daysLeft(iso) {
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return 0;
    return Math.max(0, Math.ceil((d.getTime() - Date.now()) / 86400000));
  }

  function planLabel(plan) {
    return plan === "pro_19_9" ? "19.9 专业版" : "9.9 A股版";
  }

  function switchTab(tab) {
    state.activeTab = tab;
    document.querySelectorAll(".nav-pill").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tab);
    });
    $("panelOverview").hidden = tab !== "overview";
    $("panelCodes").hidden = tab !== "codes";
    $("panelUsers").hidden = tab !== "users";
    $("panelRadar").hidden = tab !== "radar";
    if (tab === "radar") {
      loadRadar(true).catch((err) => toast(err.message, "err"));
    }
  }

  function showApp(unlocked) {
    $("viewLogin").hidden = unlocked;
    $("viewApp").hidden = !unlocked;
    $("mainNav").hidden = !unlocked;
    $("topbarActions").hidden = !unlocked;
  }

  function lockAdmin() {
    state.adminToken = "";
    sessionStorage.removeItem("ap_admin_token");
    closeDrawer();
    showApp(false);
  }

  async function loadOverview(silent = false) {
    const data = await api("/api/admin/overview", {});
    state.overview = data;
    renderAll();
    await Promise.all(["codes", "users"].map((kind) => {
      const input = $(kind === "codes" ? "codeSearchInput" : "userSearchInput");
      if (state.pages[kind] !== 1 || input.value.trim() || (kind === "codes" && state.codeFilter !== "all")) {
        return loadPage(kind);
      }
      ++state.pageRequests[kind];
      showPage(kind, { page: 1, page_size: 50, rows: data[kind], total: data.stats["total_" + kind] });
    }));
    if (!silent) toast("数据已刷新", "info");
  }

  async function loadPage(kind) {
    const input = $(kind === "codes" ? "codeSearchInput" : "userSearchInput");
    const req = ++state.pageRequests[kind];
    try {
      const data = await api("/api/admin/list", { kind, page: state.pages[kind], page_size: 50,
        search: input.value.trim(), state: kind === "codes" ? state.codeFilter : "all" });
      if (req !== state.pageRequests[kind] || !state.overview) return;
      showPage(kind, data);
    } catch (err) {
      if (req === state.pageRequests[kind]) toast(err.message, "err");
    }
  }

  function showPage(kind, data) {
    state.overview[kind] = data.rows;
    state.pages[kind] = data.page;
    const pages = Math.max(1, Math.ceil(data.total / data.page_size));
    $(kind + "Page").textContent = `第 ${data.page} / ${pages} 页 · 共 ${data.total} 条`;
    $(kind + "Prev").disabled = data.page <= 1;
    $(kind + "Next").disabled = data.page >= pages;
    (kind === "codes" ? renderCodesTable : renderUsersTable)();
  }

  async function loadRadar(silent = false) {
    const data = await api("/api/admin/market-radar", {});
    state.radar = data;
    renderRadar();
    if (!silent) toast("市场监控快照已刷新", "info");
  }

  function fmtPct(val) {
    if (val === null || val === undefined || val === "" || Number.isNaN(Number(val))) return "—";
    const n = Number(val);
    return `${n > 0 ? "+" : ""}${n.toFixed(2)}%`;
  }

  function pctClass(val) {
    if (val === null || val === undefined || val === "" || Number.isNaN(Number(val))) return "";
    const n = Number(val);
    if (n > 0) return "radar-chg-up";
    if (n < 0) return "radar-chg-down";
    return "";
  }

  function fmtNum(val, digits = 2) {
    if (val === null || val === undefined || val === "" || Number.isNaN(Number(val))) return "—";
    return Number(val).toLocaleString("zh-CN", { minimumFractionDigits: digits, maximumFractionDigits: digits });
  }

  function renderRadar() {
    const res = state.radar || {};
    const snap = res.snapshot || {};
    const symbols = snap.symbols || {};
    const universe = snap.universe || {};
    const entries = Object.entries(symbols);
    const metaParts = [];
    if (snap.updated_at) metaParts.push(`快照时间 ${snap.updated_at}`);
    if (snap.session) metaParts.push(`美股时段 ${snap.session === "open" ? "交易中" : "休市"}`);
    metaParts.push(`覆盖 ${entries.length} 只标的`);
    $("radarMeta").textContent = metaParts.join(" · ");

    const alerts = snap.alerts_today || [];
    $("radarAlerts").innerHTML = alerts.length
      ? alerts.slice().reverse().map((a) => `
          <div class="hb-item radar-alert-item">
            <span><strong>${esc(a.ticker)}</strong> · ${esc(a.action || "")} <span class="muted">${esc(a.time || "")}</span></span>
            <span class="muted">${esc(String(a.summary || "").replace(/\*\*/g, ""))}</span>
          </div>`).join("")
      : `<span class="radar-empty">${esc(res.message || "今日暂无触发阈值的告警")}</span>`;

    const groupLabel = { core: "核心", tech: "科技股", etf: "ETF" };
    $("radarGrid").innerHTML = entries.length
      ? entries.map(([sym, m]) => {
          const u = universe[sym] || {};
          const name = u.name || sym;
          const grp = groupLabel[u.group] || u.group || "";
          return `
            <div class="radar-card">
              <div class="radar-card-head">
                <span class="radar-symbol">${esc(sym)}</span>
                <span class="radar-name">${esc(name)}${grp ? " · " + esc(grp) : ""}</span>
              </div>
              <div class="radar-price">$${fmtNum(m.price)}<span class="radar-chg ${pctClass(m.change_pct)}">${fmtPct(m.change_pct)}</span></div>
              <div class="radar-metrics">
                <span>5日 <strong>${fmtPct(m.change_5d_pct)}</strong></span>
                <span>20日 <strong>${fmtPct(m.change_20d_pct)}</strong></span>
                <span>52周回撤 <strong>${fmtPct(m.drawdown_pct)}</strong></span>
                <span>RSI(14) <strong>${fmtNum(m.rsi14, 1)}</strong></span>
                <span>MA20 <strong>${fmtNum(m.ma20)}</strong></span>
                <span>MA200 <strong>${fmtNum(m.ma200)}</strong></span>
              </div>
              <div class="radar-foot muted">${esc(m.as_of || "")}</div>
            </div>`;
        }).join("")
      : `<span class="radar-empty">${esc(res.message || "暂无行情快照")}</span>`;

    const ant = snap.ant || {};
    const holdings = ant.holdings || [];
    const changes = ant.changes || [];
    const antParts = [];
    if (holdings.length) {
      antParts.push(
        `<div class="radar-ant-summary">ARK 合计持有 <strong>${fmtNum(ant.total_shares, 0)}</strong> 股 · 快照市值约 <strong>$${fmtNum(ant.total_market_value, 0)}</strong> · 截至 ${esc(ant.latest_date || "—")}${ant.carried_forward ? ` <span class="badge badge-muted" title="盘中轮次不拉取 ARK 持仓，沿用 ${esc(ant.carried_from || "最近一次早报")} 的收盘快照">沿用最近收盘快照</span>` : ""}</div>`
      );
      antParts.push(`
        <div class="table-wrap">
          <table>
            <thead><tr><th>ETF</th><th>持股数</th><th>快照市值</th><th>权重</th><th>快照日期</th></tr></thead>
            <tbody>
              ${holdings.map((h) => `
                <tr>
                  <td><strong>${esc(h.etf)}</strong></td>
                  <td>${fmtNum(h.shares, 0)}</td>
                  <td>$${fmtNum(h.market_value, 0)}</td>
                  <td>${fmtNum(h.weight, 2)}%</td>
                  <td>${esc(h.date || "—")}</td>
                </tr>`).join("")}
            </tbody>
          </table>
        </div>`);
    }
    if (changes.length) {
      antParts.push(`
        <div class="sub-section">
          <h3>本期 ARK 持仓变动</h3>
          <div class="hb-list">
            ${changes.map((c) => `
              <div class="hb-item">
                <span><strong>${c.direction === "BUY" ? "增持" : "减持"}</strong> ${fmtNum(c.delta_shares, 0)} 股（约 $${fmtNum(c.est_flow_usd, 0)}） · ${esc((c.funds || []).join("、"))}${c.rebalance ? ' <span class="badge badge-muted" title="' + esc(c.rebalance_note || "") + '">组合等比例调仓</span>' : ""}</span>
                <span class="muted">${esc(c.from || "—")} → ${esc(c.to || "—")} · ${c.qualified ? '<span class="badge badge-danger">已触发阈值</span>' : '<span class="badge badge-muted">未达阈值</span>'}</span>${c.rebalance_note ? `<span class="muted">${esc(c.rebalance_note)}</span>` : ""}
              </div>`).join("")}
          </div>
        </div>`);
    }
    $("radarAnt").innerHTML = antParts.length
      ? antParts.join("")
      : `<span class="radar-empty">${esc(res.message || "暂无 ANT（Anthropic）持仓快照，需美股早报完成一次 ARK 持仓扫描")}</span>`;
  }

  function renderAll() {
    const ov = state.overview;
    if (!ov) return;
    const stats = ov.stats || {};

    $("noteSchemaBanner").hidden = ov.note_schema_ready !== false;
    $("badgeUnusedCodes").textContent = String(stats.unused_redeem_codes ?? 0);
    $("badgeActiveUsers").textContent = String((stats.active_basic_9_9 || 0) + (stats.active_pro_19_9 || 0));

    // KPI Cards
    const activeTotal = (stats.active_basic_9_9 || 0) + (stats.active_pro_19_9 || 0);
    $("kpiGrid").innerHTML = `
      <div class="kpi-card">
        <div class="kpi-label">总订阅用户</div>
        <div class="kpi-value">${stats.total_users ?? 0}</div>
        <div class="kpi-sub">有效活跃 ${activeTotal} 人</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">有效套餐分布</div>
        <div class="kpi-value">${stats.active_pro_19_9 ?? 0} / ${stats.active_basic_9_9 ?? 0}</div>
        <div class="kpi-sub">19.9 专业版 / 9.9 标准版</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">有效月收估算 (MRR)</div>
        <div class="kpi-value">¥${stats.est_mrr_cny ?? 0}</div>
        <div class="kpi-sub">按当前生效订阅统计</div>
      </div>
      <div class="kpi-card">
        <div class="kpi-label">未兑换卡密</div>
        <div class="kpi-value">${stats.unused_redeem_codes ?? 0}</div>
        <div class="kpi-sub">总卡密记录 ${stats.total_codes ?? 0} 条</div>
      </div>
    `;

    // Top Watched
    const top = stats.top_watched || [];
    $("topWatchedList").innerHTML = top.length
      ? top.map((w) => `<span class="chip">${esc(w.market.toUpperCase())} · <strong>${esc(w.symbol)}</strong> (${w.cnt}人)</span>`).join("")
      : `<span class="muted">暂无活跃自选</span>`;

    // Heartbeats
    const hbs = stats.heartbeats || [];
    $("heartbeatsList").innerHTML = hbs.length
      ? hbs.map((h) => `
          <div class="hb-item">
            <span><strong>${esc(h.market.toUpperCase())}</strong> · ${esc(h.runner_role === "cloud" ? "云端" : h.runner_role)} · ${esc(h.status)} · ${esc(h.batch_id || "")}</span>
            <span class="muted">${esc(fmtDate(h.updated_at))}</span>
          </div>
        `).join("")
      : `<span class="muted">暂无调度心跳记录</span>`;

  }

  function renderCodesTable() {
    const filtered = state.overview?.codes || [];
    const tbody = $("codesTableBody");
    if (!filtered.length) {
      tbody.innerHTML = `<tr><td colspan="7" class="muted" style="text-align:center;padding:24px;">暂无匹配的卡密记录</td></tr>`;
      return;
    }

    tbody.innerHTML = filtered.map((c) => {
      const used = c.used_by != null || Boolean(c.used_at);
      const noteHtml = c.note
        ? `<span class="note-text">${esc(c.note)}</span>`
        : `<span class="note-empty">未标注</span>`;
      return `
        <tr>
          <td class="mono"><strong>${esc(c.code)}</strong></td>
          <td>
            <div class="note-cell">
              ${noteHtml}
              <button type="button" class="btn btn-ghost btn-xs" data-act="edit-code-note" data-code="${esc(c.code)}" data-note="${esc(c.note || "")}">备注</button>
            </div>
          </td>
          <td><span class="badge ${c.plan === "pro_19_9" ? "badge-brand" : "badge-muted"}">${esc(planLabel(c.plan))}</span> · ${c.days}天</td>
          <td><span class="badge ${used ? "badge-muted" : "badge-ok"}">${used ? "已使用" : "未使用"}</span></td>
          <td class="mono">${esc(c.used_by_sub_code || "—")}</td>
          <td class="muted">${esc(fmtDate(c.created_at))}</td>
          <td class="col-actions">
            <button type="button" class="btn btn-secondary btn-xs" data-act="copy-code" data-code="${esc(c.code)}">复制</button>
            ${used ? "" : `<button type="button" class="btn btn-primary btn-xs" data-act="activate-code" data-code="${esc(c.code)}" data-note="${esc(c.note || "")}">新开户</button> <button type="button" class="btn btn-secondary btn-xs" data-act="renew-code" data-code="${esc(c.code)}">续期原账户</button>`}
          </td>
        </tr>
      `;
    }).join("");
  }

  function renderUsersTable() {
    const filtered = state.overview?.users || [];
    const tbody = $("usersTableBody");
    if (!filtered.length) {
      tbody.innerHTML = `<tr><td colspan="6" class="muted" style="text-align:center;padding:24px;">暂无匹配的订阅用户</td></tr>`;
      return;
    }

    tbody.innerHTML = filtered.map((u) => {
      const left = daysLeft(u.expires_at);
      const isPaused = u.status === "paused";
      const isExpired = u.status === "expired" || new Date(u.expires_at).getTime() <= Date.now();
      const statusBadge = isPaused
        ? `<span class="badge badge-warn">已暂停</span>`
        : isExpired
        ? `<span class="badge badge-danger">已到期</span>`
        : `<span class="badge badge-ok">生效中 · 剩 ${left} 天</span>`;
      const chanText = u.channel_configured
        ? `<span class="badge badge-ok">${esc(u.channel_type || "已绑定")}</span>`
        : `<span class="badge badge-warn">未绑定</span>`;
      const noteDisplay = u.note
        ? `<div class="note-text">${esc(u.note)}</div>`
        : `<div class="note-empty">未备注客户</div>`;

      return `
        <tr>
          <td>
            ${noteDisplay}
            <div class="mono muted">${esc(u.sub_code)}</div>
          </td>
          <td><span class="badge ${u.plan === "pro_19_9" ? "badge-brand" : "badge-muted"}">${esc(planLabel(u.plan))}</span>${u.policy_alert_enabled ? ` <span class="badge badge-brand">+政策速报</span>` : ""}${(u.dca_selected || []).length ? ` <span class="badge badge-ok">+回撤 ${u.dca_selected.length} 项</span>` : ""}${u.vol_monitor_enabled ? ` <span class="badge badge-warn">+VIX/VXN</span>` : ""}${u.ai_analysis_enabled ? ` <span class="badge badge-ok">+AI解读</span>` : ""}</td>
          <td>${statusBadge}</td>
          <td>${chanText}</td>
          <td>${u.watchlist_count ?? 0} 只 / 预警 ${u.urgent_count ?? 0} 只</td>
          <td class="col-actions">
            <button type="button" class="btn btn-primary btn-xs" data-act="open-drawer" data-sub="${esc(u.sub_code)}">管理</button>
            <button type="button" class="btn btn-secondary btn-xs" data-act="toggle-status" data-sub="${esc(u.sub_code)}" data-next="${isPaused ? "active" : "paused"}">${isPaused ? "恢复" : "暂停"}</button>
            <button type="button" class="btn btn-danger btn-xs" data-act="delete-user" data-sub="${esc(u.sub_code)}" data-note="${esc(u.note || "")}">删除</button>
          </td>
        </tr>
      `;
    }).join("");
  }

  // Drawer for Single User
  async function openDrawer(subCode, triggerBtn) {
    const req = ++state.drawerRequest;
    await withBtn(triggerBtn, "加载...", async () => {
      const res = await api("/api/admin/user-inspect", { sub_code: subCode });
      if (req !== state.drawerRequest) return;
      $("routeResult").textContent = "";
      $("routeTicker").value = "";
      $("drawerStockInput").value = "";
      $("stockMatches").textContent = "";
      state.stocks = [];
      state.drawerUser = res.subscriber;
      state.drawerWatchlists = (res.subscriber.watchlists || []).map((w) => ({ ...w }));
      renderDrawer();
      $("drawerBackdrop").hidden = false;
      $("userDrawer").hidden = false;
      $("userDrawer").setAttribute("aria-hidden", "false");
    });
  }

  function closeDrawer() {
    ++state.drawerRequest;
    $("drawerBackdrop").hidden = true;
    $("userDrawer").hidden = true;
    $("userDrawer").setAttribute("aria-hidden", "true");
    state.drawerUser = null;
  }

  function renderDrawer() {
    const u = state.drawerUser;
    if (!u) return;
    $("drawerUserTitle").textContent = u.note ? `${u.note}（${u.sub_code}）` : u.sub_code;
    $("drawerPlanBadge").textContent = planLabel(u.plan);
    $("drawerPlanBadge").className = `badge ${u.plan === "pro_19_9" ? "badge-brand" : "badge-muted"}`;
    $("drawerStatusBadge").textContent = u.status === "paused" ? "已暂停" : u.is_active ? `剩余 ${daysLeft(u.expires_at)} 天` : "已到期";
    $("drawerStatusBadge").className = `badge ${u.is_active ? "badge-ok" : "badge-warn"}`;
    $("drawerMeta").textContent = `到期时间：${fmtDate(u.expires_at)}`;
    $("drawerNoteInput").value = u.note || "";
    $("btnDrawerToggleStatus").textContent = u.status === "paused" ? "恢复推送" : "暂停推送";

    $("drawerChannelMask").textContent = u.channel_configured
      ? `当前：${u.channel_type} (${u.channel_target_masked})`
      : "尚未绑定通道";
    const radios = document.querySelectorAll('input[name="dChan"]');
    radios.forEach((r) => {
      r.checked = r.value === (u.channel_type || "feishu");
    });
    $("drawerChannelTarget").value = "";

    const isPro = u.plan === "pro_19_9";
    $("drawerUsDcaBasicHint").hidden = isPro;
    $("drawerVolWrap").hidden = false;
    $("drawerVolCheck").disabled = !isPro;
    // 9.9 也送 3 只 A 股自选，自选区一律可见，只是额度与市场受限
    $("drawerProWatchlist").hidden = false;
    const usOption = document.querySelector('#drawerStockMarket option[value="us"]');
    if (usOption) usOption.disabled = !u.limits.us_full_access;
    if (!u.limits.us_full_access) $("drawerStockMarket").value = "cn";
    $("drawerPolicyCheck").checked = Boolean(u.policy_alert_enabled);
    $("drawerVolCheck").checked = Boolean(u.vol_monitor_enabled);
    $("drawerAiCheck").checked = Boolean(u.ai_analysis_enabled);
    renderDcaChecks();
    $("drawerBasicHint").hidden = isPro;
    renderDrawerWatchlists();

    const dels = u.recent_deliveries || [];
    $("drawerDeliveries").innerHTML = dels.length
      ? dels.map((d) => `
          <div class="delivery-item">
            <span class="mono">${esc(d.market.toUpperCase())} · ${esc(d.batch_id)}</span>
            <span class="badge ${d.status === "accepted" ? "badge-ok" : "badge-warn"}">${esc(d.status)}</span>
          </div>
        `).join("")
      : `<span class="muted">暂无投递记录</span>`;
  }

  function renderDcaChecks() {
    const u = state.drawerUser;
    if (!u) return;
    const catalog = u.dca_catalog || [];
    const selected = new Set(u.dca_selected || []);
    $("drawerDcaSummary").textContent = `已选 ${selected.size}/${catalog.filter((c) => c.allowed).length} 项`;
    $("drawerDcaChecks").innerHTML = catalog.map((c) => `
      <label class="${c.allowed ? "" : "is-disabled"}" title="${c.allowed ? "" : "19.9 元专业版专享"}">
        <input type="checkbox" data-dca-key="${esc(c.key)}" ${selected.has(c.key) ? "checked" : ""} ${c.allowed ? "" : "disabled"}>
        <span>${esc(c.label)}${c.market === "US" ? " · 美股" : ""}</span>
      </label>
    `).join("");
  }

  function renderDrawerWatchlists() {
    const u = state.drawerUser;
    if (!u) return;
    const list = state.drawerWatchlists;
    const urgCount = list.filter((w) => Number(w.urgent) === 1).length;
    $("drawerQuotaText").textContent = `收藏 ${list.length}/${u.limits.max_watchlist} · 盘中预警 ${urgCount}/${u.limits.max_urgent}`;

    if (!list.length) {
      $("drawerWatchlistRows").innerHTML = `<div class="muted" style="padding:8px 0;">暂未添加自选股</div>`;
      return;
    }

    $("drawerWatchlistRows").innerHTML = list.map((w, idx) => `
      <div class="wl-item">
        <span><strong>${esc(w.market.toUpperCase())}</strong> · <span class="mono">${esc(w.symbol)}</span> ${esc(w.name)} ${w.verified ? "" : '<span class="badge badge-warn">待目录核验</span>'}</span>
        <div class="wl-opts">
          ${u.limits.max_urgent > 0 ? `<label><input type="checkbox" data-wl-urg="${idx}" ${Number(w.urgent) === 1 ? "checked" : ""}> 实时预警</label>` : ""}
          <button type="button" class="btn btn-ghost btn-xs" data-wl-del="${idx}">移除</button>
        </div>
      </div>
    `).join("");
  }

  // Event Bindings
  $("btnUnlock").addEventListener("click", async () => {
    const tok = ($("adminTokenInput").value || "").trim();
    if (!tok) return toast("请输入管理员口令", "err");
    state.adminToken = tok;
    await withBtn($("btnUnlock"), "验证中...", async () => {
      try {
        await loadOverview(true);
        sessionStorage.setItem("ap_admin_token", tok);
        showApp(true);
        toast("已解锁站长管理台");
      } catch (err) {
        state.adminToken = "";
        toast(err.message, "err");
      }
    });
  });

  $("adminTokenInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter") $("btnUnlock").click();
  });

  $("btnLogoutAdmin").addEventListener("click", () => {
    lockAdmin();
    toast("已锁定管理台", "info");
  });

  $("btnRefreshAll").addEventListener("click", async () => {
    await withBtn($("btnRefreshAll"), "刷新中...", async () => {
      try {
        await loadOverview(false);
        if (state.activeTab === "radar") await loadRadar(true);
      } catch (err) {
        toast(err.message, "err");
      }
    });
  });

  $("btnRefreshRadar").addEventListener("click", async () => {
    await withBtn($("btnRefreshRadar"), "刷新中...", async () => {
      try {
        await loadRadar(false);
      } catch (err) {
        toast(err.message, "err");
      }
    });
  });

  $("btnCopySql").addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText(MIGRATION_SQL);
      toast("已复制 2 行 SQL，粘贴到 Supabase SQL Editor 执行即可");
    } catch {
      toast("请手动从 schema.sql 复制 ALTER TABLE 语句", "info");
    }
  });

  document.querySelectorAll(".nav-pill").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  // Generate Codes with Note
  $("btnGenCodes").addEventListener("click", async () => {
    const plan = $("genPlan").value;
    const days = Number($("genDays").value || 30);
    const count = Number($("genCount").value || 1);
    const note = ($("genNote").value || "").trim();

    await withBtn($("btnGenCodes"), "生成中...", async () => {
      try {
        const res = await api("/api/admin/gen-codes", { plan, days, count, note });
        $("generatedCodesBox").value = (res.codes || []).join("\n");
        $("generatedNoteTag").textContent = note ? `备注：${note}` : "未填备注";
        $("generatedResult").hidden = false;
        $("btnCopyGenerated").hidden = false;
        $("genNote").value = "";
        toast(res.message || "生成成功");
        await loadOverview(true);
      } catch (err) {
        toast(err.message, "err");
      }
    });
  });

  $("btnCopyGenerated").addEventListener("click", async () => {
    const text = $("generatedCodesBox").value;
    if (!text) return;
    await navigator.clipboard.writeText(text);
    toast("已复制全部卡密");
  });

  // Code filters & search
  $("codeFilterGroup").addEventListener("click", (e) => {
    const btn = e.target.closest(".seg-btn");
    if (!btn) return;
    state.codeFilter = btn.dataset.filter;
    document.querySelectorAll("#codeFilterGroup .seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
    state.pages.codes = 1;
    loadPage("codes");
  });
  for (const kind of ["codes", "users"]) {
    let timer;
    $(kind === "codes" ? "codeSearchInput" : "userSearchInput").addEventListener("input", () => {
      clearTimeout(timer);
      ++state.pageRequests[kind];
      state.pages[kind] = 1;
      timer = setTimeout(() => loadPage(kind), 250);
    });
    for (const [suffix, step] of [["Prev", -1], ["Next", 1]]) {
      $(kind + suffix).addEventListener("click", () => {
        state.pages[kind] = Math.max(1, state.pages[kind] + step);
        loadPage(kind);
      });
    }
  }

  // Codes table delegated actions
  $("codesTableBody").addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-act]");
    if (!btn) return;
    const act = btn.dataset.act;
    const code = btn.dataset.code;

    if (act === "copy-code") {
      await navigator.clipboard.writeText(code);
      toast(`已复制卡密 ${code}`);
      return;
    }

    if (act === "edit-code-note") {
      const next = window.prompt(`为卡密 ${code} 填写客户备注名：`, btn.dataset.note || "");
      if (next === null) return;
      await withBtn(btn, "...", async () => {
        try {
          await api("/api/admin/code-note", { code, note: next.trim() });
          const target = (state.overview.codes || []).find((c) => c.code === code);
          if (target) target.note = next.trim();
          renderCodesTable();
          toast("卡密备注已更新");
        } catch (err) {
          toast(err.message, "err");
        }
      });
      return;
    }

    if (act === "activate-code" || act === "renew-code") {
      const renew = act === "renew-code";
      const value = window.prompt(renew ? "输入需要续期的原订阅码" : `新开户 · ${code}，可填写客户备注`, renew ? "" : btn.dataset.note || "");
      if (value === null || (renew && !value.trim())) return;
      await withBtn(btn, "处理中...", async () => {
        try {
          const payload = { code, operation: renew ? "renew" : "new" };
          if (renew) {
            const before = (await api("/api/admin/user-inspect", { sub_code: value.trim() })).subscriber;
            if (!window.confirm(`为 ${before.note || before.sub_code} 续期？当前到期时间 ${fmtDate(before.expires_at)}`)) return;
            payload.sub_code = before.sub_code;
          } else {
            payload.note = value.trim();
          }
          const res = await api("/api/admin/activate-code", payload);
          toast(renew ? `续期完成：${fmtDate(res.previous_expires_at)} → ${fmtDate(res.subscriber.expires_at)}` : res.message);
          await loadOverview(true);
          switchTab("users");
          if (res.subscriber && res.subscriber.sub_code) {
            await openDrawer(res.subscriber.sub_code, null);
          }
        } catch (err) {
          toast(err.message, "err");
        }
      });
    }
  });

  // Users table delegated actions
  $("usersTableBody").addEventListener("click", async (e) => {
    const btn = e.target.closest("button[data-act]");
    if (!btn) return;
    const act = btn.dataset.act;
    const sub = btn.dataset.sub;

    if (act === "open-drawer") {
      try {
        await openDrawer(sub, btn);
      } catch (err) {
        toast(err.message, "err");
      }
      return;
    }

    if (act === "toggle-status") {
      const nextStatus = btn.dataset.next;
      await withBtn(btn, "...", async () => {
        try {
          const res = await api("/api/admin/user-status", { sub_code: sub, status: nextStatus });
          const target = (state.overview.users || []).find((u) => u.sub_code === sub);
          if (target) target.status = nextStatus;
          renderUsersTable();
          toast(res.message || "状态已更新");
        } catch (err) {
          toast(err.message, "err");
        }
      });
      return;
    }

    if (act === "delete-user") {
      await deleteUserWithConfirm(sub, btn.dataset.note || "", btn);
    }
  });

  async function deleteUserWithConfirm(subCode, note, btn) {
    const label = note ? `${note}（${subCode}）` : subCode;
    const ok = window.confirm(
      `确认彻底删除用户 ${label} 吗？\n\n将同时清除其账号、加密推送通道、自选股配置、投递回执及已使用的卡密记录，此操作不可恢复！`
    );
    if (!ok) return;
    await withBtn(btn, "删除中...", async () => {
      try {
        const res = await api("/api/admin/user-delete", { sub_code: subCode });
        if (state.drawerUser && state.drawerUser.sub_code === subCode) {
          closeDrawer();
        }
        await loadOverview(true);
        toast(res.message || "用户已彻底删除");
      } catch (err) {
        toast(err.message, "err");
      }
    });
  }

  // Drawer interactions
  $("btnCloseDrawer").addEventListener("click", closeDrawer);
  $("drawerBackdrop").addEventListener("click", closeDrawer);

  $("btnSaveUserNote").addEventListener("click", async () => {
    if (!state.drawerUser) return;
    const note = ($("drawerNoteInput").value || "").trim();
    await withBtn($("btnSaveUserNote"), "保存中...", async () => {
      try {
        const res = await api("/api/admin/user-note", { sub_code: state.drawerUser.sub_code, note });
        if (res.subscriber.sub_code !== state.drawerUser?.sub_code) return;
        state.drawerUser.note = res.subscriber.note;
        const row = (state.overview.users || []).find((u) => u.sub_code === state.drawerUser.sub_code);
        if (row) row.note = res.subscriber.note;
        renderDrawer();
        renderUsersTable();
        toast("客户备注已保存");
      } catch (err) {
        toast(err.message, "err");
      }
    });
  });

  $("btnDrawerToggleStatus").addEventListener("click", async () => {
    if (!state.drawerUser) return;
    const next = state.drawerUser.status === "paused" ? "active" : "paused";
    await withBtn($("btnDrawerToggleStatus"), "更新中...", async () => {
      try {
        const res = await api("/api/admin/user-status", { sub_code: state.drawerUser.sub_code, status: next });
        if (res.subscriber.sub_code !== state.drawerUser?.sub_code) return;
        state.drawerUser.status = res.subscriber.status;
        const row = (state.overview.users || []).find((u) => u.sub_code === state.drawerUser.sub_code);
        if (row) row.status = res.subscriber.status;
        renderDrawer();
        renderUsersTable();
        toast(res.message || "状态已更新");
      } catch (err) {
        toast(err.message, "err");
      }
    });
  });

  $("btnDrawerDeleteUser").addEventListener("click", async () => {
    if (!state.drawerUser) return;
    await deleteUserWithConfirm(state.drawerUser.sub_code, state.drawerUser.note || "", $("btnDrawerDeleteUser"));
  });

  $("btnSaveUserChannel").addEventListener("click", async () => {
    if (!state.drawerUser) return;
    const checked = document.querySelector('input[name="dChan"]:checked');
    const ctype = checked ? checked.value : "feishu";
    const ctarget = ($("drawerChannelTarget").value || "").trim();
    if (!ctarget) return toast("请输入 Webhook 地址或 Token", "err");
    await withBtn($("btnSaveUserChannel"), "保存中...", async () => {
      try {
        const res = await api("/api/admin/user-channel", {
          sub_code: state.drawerUser.sub_code,
          channel_type: ctype,
          channel_target: ctarget,
        });
        if (res.subscriber.sub_code !== state.drawerUser?.sub_code) return;
        Object.assign(state.drawerUser, res.subscriber);
        const row = (state.overview.users || []).find((u) => u.sub_code === state.drawerUser.sub_code);
        if (row) {
          row.channel_type = res.subscriber.channel_type;
          row.channel_configured = res.subscriber.channel_configured;
        }
        renderDrawer();
        renderUsersTable();
        toast(res.message || "通道已保存");
      } catch (err) {
        toast(err.message, "err");
      }
    });
  });

  async function runAdminTestPush(btn, mode, market) {
    if (!state.drawerUser) return;
    await withBtn(btn, "发送中...", async () => {
      try {
        const res = await api("/api/admin/user-test-push", {
          sub_code: state.drawerUser.sub_code,
          mode,
          market,
        });
        toast(res.message || "测试消息已发送");
      } catch (err) {
        toast(err.message, "err");
      }
    });
  }

  $("btnRoutePreview").addEventListener("click", async () => {
    const user = state.drawerUser;
    if (!user) return;
    await withBtn($("btnRoutePreview"), "查询中...", async () => {
      try {
        const result = await api("/api/admin/user-route-preview", { sub_code: user.sub_code,
          market: $("routeMarket").value, ticker: $("routeTicker").value.trim() });
        if (state.drawerUser?.sub_code !== user.sub_code) return;
        const outcome = result.eligible ? `符合投递条件 · ${result.channel}` : result.reasons.join("；");
        $("routeResult").textContent = [outcome, result.verification, "仅预览，未发送"].filter(Boolean).join(" · ");
      } catch (err) { toast(err.message, "err"); }
    });
  });

  $("btnAdminPingPush").addEventListener("click", () => runAdminTestPush($("btnAdminPingPush"), "ping", "us"));
  $("btnAdminSimUs").addEventListener("click", () => runAdminTestPush($("btnAdminSimUs"), "intraday", "us"));
  $("btnAdminSimCn").addEventListener("click", () => runAdminTestPush($("btnAdminSimCn"), "intraday", "cn"));

  $("drawerDcaChecks").addEventListener("change", async (e) => {
    const box = e.target.closest("input[data-dca-key]");
    if (!box || !state.drawerUser) return;
    const u = state.drawerUser;
    const picked = Array.from(document.querySelectorAll("#drawerDcaChecks input[data-dca-key]:checked"))
      .map((el) => el.getAttribute("data-dca-key"));
    const inputs = Array.from(document.querySelectorAll("#drawerDcaChecks input[data-dca-key]"));
    inputs.forEach((el) => { el.disabled = true; });
    try {
      const res = await api("/api/admin/user-entitlements", {
        sub_code: u.sub_code,
        dca_targets: picked,
      });
      Object.assign(state.drawerUser, {
        dca_targets: res.subscriber.dca_targets,
        dca_selected: res.subscriber.dca_selected,
        us_dca_enabled: res.subscriber.us_dca_enabled,
      });
      const row = (state.overview.users || []).find((r) => r.sub_code === u.sub_code);
      if (row) {
        row.dca_selected = res.subscriber.dca_selected;
        row.us_dca_enabled = res.subscriber.us_dca_enabled;
      }
      renderDcaChecks();
      renderUsersTable();
      toast(res.message || "指数回撤提醒已更新");
    } catch (err) {
      renderDcaChecks();
      toast(err.message, "err");
    }
  });

  $("drawerPolicyCheck").addEventListener("change", async (e) => {
    if (!state.drawerUser) return;
    const checked = Boolean(e.target.checked);
    e.target.disabled = true;
    try {
      const res = await api("/api/admin/user-entitlements", {
        sub_code: state.drawerUser.sub_code,
        policy_alert_enabled: checked,
      });
      if (res.subscriber.sub_code !== state.drawerUser?.sub_code) return;
      state.drawerUser.policy_alert_enabled = Boolean(res.subscriber.policy_alert_enabled);
      const row = (state.overview.users || []).find((u) => u.sub_code === state.drawerUser.sub_code);
      if (row) row.policy_alert_enabled = state.drawerUser.policy_alert_enabled;
      renderUsersTable();
      toast(res.message || "已更新政策速报权益");
    } catch (err) {
      e.target.checked = !checked;
      toast(err.message, "err");
    } finally {
      e.target.disabled = false;
    }
  });

  $("drawerVolCheck").addEventListener("change", async (e) => {
    if (!state.drawerUser) return;
    const checked = Boolean(e.target.checked);
    e.target.disabled = true;
    try {
      const res = await api("/api/admin/user-entitlements", {
        sub_code: state.drawerUser.sub_code,
        vol_monitor_enabled: checked,
      });
      if (res.subscriber.sub_code !== state.drawerUser?.sub_code) return;
      state.drawerUser.vol_monitor_enabled = Boolean(res.subscriber.vol_monitor_enabled);
      const row = (state.overview.users || []).find((u) => u.sub_code === state.drawerUser.sub_code);
      if (row) row.vol_monitor_enabled = state.drawerUser.vol_monitor_enabled;
      renderUsersTable();
      toast(res.message || "已更新 VIX & VXN 波动率监测权益");
    } catch (err) {
      e.target.checked = !checked;
      toast(err.message, "err");
    } finally {
      e.target.disabled = false;
    }
  });

  $("drawerAiCheck").addEventListener("change", async (e) => {
    if (!state.drawerUser) return;
    const checked = Boolean(e.target.checked);
    e.target.disabled = true;
    try {
      const res = await api("/api/admin/user-entitlements", {
        sub_code: state.drawerUser.sub_code,
        ai_analysis_enabled: checked,
      });
      if (res.subscriber.sub_code !== state.drawerUser?.sub_code) return;
      state.drawerUser.ai_analysis_enabled = Boolean(res.subscriber.ai_analysis_enabled);
      const row = (state.overview.users || []).find((u) => u.sub_code === state.drawerUser.sub_code);
      if (row) row.ai_analysis_enabled = state.drawerUser.ai_analysis_enabled;
      renderUsersTable();
      toast(res.message || "已更新 AI 深度解读权益");
    } catch (err) {
      e.target.checked = !checked;
      toast(err.message, "err");
    } finally {
      e.target.disabled = false;
    }
  });

  let directoryRequest = 0;
  function clearStockMatches() {
    ++directoryRequest;
    state.stocks = [];
    $("stockMatches").textContent = "";
  }
  $("drawerStockMarket").addEventListener("change", clearStockMatches);
  $("drawerStockInput").addEventListener("input", clearStockMatches);
  $("btnDrawerAddStock").addEventListener("click", async () => {
    const market = $("drawerStockMarket").value;
    const query = $("drawerStockInput").value.trim();
    if (!query) return toast("请输入证券代码或名称", "err");
    const req = ++directoryRequest;
    const drawer = state.drawerRequest;
    await withBtn($("btnDrawerAddStock"), "查询中...", async () => {
      try {
        const data = await api("/api/admin/directory", { market, query });
        if (req !== directoryRequest || state.drawerRequest !== drawer) return;
        state.stocks = data.rows.map(r => ({ ...r, market }));
        $("stockMatches").innerHTML = state.stocks.map((r,i) =>
          `<button type="button" class="btn btn-secondary btn-sm" data-stock="${i}">${esc(r.symbol)} · ${esc(r.name)} · ${esc(r.exchange)}</button>`
        ).join(" ") || "目录无匹配，请核对市场或代码。";
        if (data.warning) toast(data.warning, "info");
      } catch (err) { clearStockMatches(); toast(err.message, "err"); }
    });
  });
  $("stockMatches").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-stock]");
    if (!btn) return;
    const row = state.stocks[Number(btn.dataset.stock)];
    if (!row) return;
    const existing = state.drawerWatchlists.find(w => w.market === row.market && w.symbol === row.symbol);
    if (existing) Object.assign(existing, { name: row.name, verified: 1 });
    else state.drawerWatchlists.push({ market: row.market, symbol: row.symbol, name: row.name,
      verified: 1, urgent: 0, spotlight: row.market === "us" ? 1 : 0 });
    $("drawerStockInput").value = "";
    clearStockMatches();
    renderDrawerWatchlists();
  });

  $("drawerWatchlistRows").addEventListener("change", (e) => {
    const idx = e.target.dataset.wlUrg;
    if (idx === undefined) return;
    state.drawerWatchlists[Number(idx)].urgent = e.target.checked ? 1 : 0;
    renderDrawerWatchlists();
  });

  $("drawerWatchlistRows").addEventListener("click", (e) => {
    const idx = e.target.dataset.wlDel;
    if (idx === undefined) return;
    state.drawerWatchlists.splice(Number(idx), 1);
    renderDrawerWatchlists();
  });

  $("btnSaveUserWatchlist").addEventListener("click", async () => {
    if (!state.drawerUser) return;
    await withBtn($("btnSaveUserWatchlist"), "保存中...", async () => {
      try {
        const res = await api("/api/admin/user-watchlist", {
          sub_code: state.drawerUser.sub_code,
          items: state.drawerWatchlists,
        });
        if (res.subscriber.sub_code !== state.drawerUser?.sub_code) return;
        state.drawerUser.watchlists = res.subscriber.watchlists;
        state.drawerWatchlists = res.subscriber.watchlists.map((w) => ({ ...w }));
        const row = (state.overview.users || []).find((u) => u.sub_code === state.drawerUser.sub_code);
        if (row) {
          row.watchlist_count = state.drawerWatchlists.length;
          row.urgent_count = state.drawerWatchlists.filter((w) => Number(w.urgent) === 1).length;
        }
        renderDrawerWatchlists();
        renderUsersTable();
        toast("自选股配置已保存");
      } catch (err) {
        toast(err.message, "err");
      }
    });
  });

  // Auto-unlock via #admin=<token> hash or saved session token
  async function boot() {
    const hash = window.location.hash || "";
    const match = hash.match(/admin=([^&]+)/);
    if (match && match[1]) {
      state.adminToken = decodeURIComponent(match[1]);
      sessionStorage.setItem("ap_admin_token", state.adminToken);
      history.replaceState(null, "", window.location.pathname);
    }
    if (state.adminToken) {
      try {
        await loadOverview(true);
        showApp(true);
        return;
      } catch {
        lockAdmin();
      }
    }
    showApp(false);
  }

  boot();
})();
