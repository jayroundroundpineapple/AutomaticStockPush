"use strict";

const $ = (id) => document.getElementById(id);

const CHANNEL_GUIDES = {
  feishu: "飞书：在群设置 -> 群机器人 -> 添加自定义机器人，复制 Webhook（https://open.feishu.cn/open-apis/bot/v2/hook/...）",
  wecom: "企业微信：在内部群 -> 添加群机器人，复制 Webhook（https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...）",
  bark: "iPhone Bark：安装 Bark App 后复制推送地址（如 https://api.day.app/你的Key/），支持锁屏弹窗强提醒",
  pushplus: "个人微信 PushPlus：在 pushplus.plus 官网微信扫码开通后复制个人 Token（32位字符，不需完整URL）",
};

let currentUser = null;
let draftWatchlist = [];
let watchlistDirty = false;
let searchMarket = "us";
let adminToken = "";
let generatedCodes = [];

function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = String(text);
  if (cls) node.className = cls;
  return node;
}

function flash(msg, isError = false) {
  const box = $("flash");
  if (!msg) {
    box.hidden = true;
    box.textContent = "";
    box.className = "";
    return;
  }
  box.hidden = false;
  box.textContent = msg;
  box.className = isError ? "error" : "";
}

async function postJson(route, payload = {}, auth = "") {
  const headers = { "Content-Type": "application/json" };
  if (auth) headers.Authorization = "Bearer " + auth;
  const resp = await fetch(route, {
    method: "POST",
    headers,
    body: JSON.stringify(payload),
  });
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    throw new Error(data.error || "请求失败 (" + resp.status + ")");
  }
  return data;
}

function switchTab(tabName) {
  $("viewAuth").hidden = tabName !== "auth";
  $("viewWorkspace").hidden = tabName !== "workspace";
  $("viewAdmin").hidden = tabName !== "admin";
  $("tabAuth").setAttribute("aria-pressed", tabName === "auth" ? "true" : "false");
  $("tabWorkspace").setAttribute("aria-pressed", tabName === "workspace" ? "true" : "false");
  $("tabAdmin").setAttribute("aria-pressed", tabName === "admin" ? "true" : "false");
}

function formatUtc(isoStr) {
  if (!isoStr) return "—";
  const d = new Date(isoStr);
  return Number.isNaN(d.getTime()) ? isoStr : d.toLocaleString("zh-CN", { hour12: false });
}

function renderWorkspace(user) {
  currentUser = user;
  sessionStorage.setItem("autopush-sub-code", user.sub_code);
  $("tabWorkspace").hidden = false;

  $("wsSubCode").textContent = user.sub_code;
  $("wsPlanBadge").textContent = user.plan_label;
  $("wsPlanBadge").className = "badge " + (user.plan === "pro_19_9" ? "ok" : "");

  const statusBadge = $("wsStatusBadge");
  if (user.is_active) {
    statusBadge.textContent = "推送生效中 · 剩 " + user.days_remaining + " 天";
    statusBadge.className = "badge ok";
  } else if (user.status === "paused") {
    statusBadge.textContent = "已暂停推送";
    statusBadge.className = "badge warn";
  } else {
    statusBadge.textContent = "已到期，请续期";
    statusBadge.className = "badge bad";
  }

  $("wsExpiry").textContent = "到期时间：" + formatUtc(user.expires_at);
  $("btnTogglePause").textContent = user.status === "paused" ? "恢复推送" : "暂停推送";
  $("btnTogglePause").disabled = user.status === "expired";

  // Channel state (masked only; never displays plaintext secret from DB)
  const activeType = user.channel_type || "feishu";
  for (const radio of document.querySelectorAll('input[name="channelType"]')) {
    radio.checked = radio.value === activeType;
  }
  $("channelGuide").textContent = CHANNEL_GUIDES[activeType] || "";
  $("channelTarget").value = "";
  $("channelStatus").textContent = user.channel_configured
    ? "已绑定 " + activeType + "（" + user.channel_target_masked + "）"
    : "尚未绑定推送通道";

  // Watchlist state
  const isPro = user.plan === "pro_19_9";
  $("basicUpgradeNotice").hidden = isPro;
  $("proWatchlistPanel").hidden = !isPro;

  draftWatchlist = (user.watchlists || []).map((w) => ({
    market: w.market,
    symbol: w.symbol,
    name: w.name || w.symbol,
    urgent: Boolean(w.urgent),
    spotlight: Boolean(w.spotlight),
  }));
  watchlistDirty = false;
  renderWatchlistTable();
  renderDeliveries(user.recent_deliveries || []);
}

function renderWatchlistTable() {
  if (!currentUser) return;
  const maxW = currentUser.limits.max_watchlist;
  const maxU = currentUser.limits.max_urgent;
  const usedW = draftWatchlist.length;
  const usedU = draftWatchlist.filter((w) => w.urgent).length;

  const counters = $("quotaCounters");
  counters.replaceChildren(
    el("span", "自选收藏：" + usedW + " / " + maxW, "quota-pill"),
    el("span", "盘中实时预警：" + usedU + " / " + maxU, "quota-pill")
  );
  $("watchlistDirtyHint").textContent = watchlistDirty ? "有未保存修改，请记得点击右侧「保存自选配置」" : "配置与云端同步";

  const tbody = $("watchlistRows");
  tbody.replaceChildren();
  if (!draftWatchlist.length) {
    const tr = el("tr");
    const td = el("td", "暂无自选股，请在上方搜索或直接输入代码添加。");
    td.colSpan = 5;
    td.className = "muted";
    tr.append(td);
    tbody.append(tr);
    return;
  }

  draftWatchlist.forEach((item, idx) => {
    const tr = el("tr");
    tr.append(el("td", item.market === "us" ? "美股" : "A股"));

    const nameTd = el("td");
    nameTd.append(el("strong", item.symbol));
    if (item.name && item.name !== item.symbol) {
      nameTd.append(el("span", " · " + item.name, "muted"));
    }
    tr.append(nameTd);

    const urgTd = el("td");
    const urgBox = document.createElement("input");
    urgBox.type = "checkbox";
    urgBox.checked = item.urgent;
    urgBox.onchange = () => {
      if (urgBox.checked && draftWatchlist.filter((x) => x.urgent).length >= maxU) {
        urgBox.checked = false;
        flash("盘中实时预警最多开启 " + maxU + " 只，请先取消其他标的。", true);
        return;
      }
      item.urgent = urgBox.checked;
      watchlistDirty = true;
      renderWatchlistTable();
    };
    urgTd.append(urgBox);
    tr.append(urgTd);

    const spotTd = el("td");
    if (item.market === "us") {
      const spotBox = document.createElement("input");
      spotBox.type = "checkbox";
      spotBox.checked = item.spotlight;
      spotBox.onchange = () => {
        item.spotlight = spotBox.checked;
        watchlistDirty = true;
        renderWatchlistTable();
      };
      spotTd.append(spotBox);
    } else {
      spotTd.append(el("span", "—", "muted"));
    }
    tr.append(spotTd);

    const opTd = el("td");
    const rmBtn = el("button", "移除");
    rmBtn.type = "button";
    rmBtn.onclick = () => {
      draftWatchlist.splice(idx, 1);
      watchlistDirty = true;
      renderWatchlistTable();
    };
    opTd.append(rmBtn);
    tr.append(opTd);
    tbody.append(tr);
  });
}

function renderDeliveries(rows) {
  const tbody = $("deliveryRows");
  tbody.replaceChildren();
  if (!rows.length) {
    const tr = el("tr");
    const td = el("td", "暂无投递记录");
    td.colSpan = 5;
    td.className = "muted";
    tr.append(td);
    tbody.append(tr);
    return;
  }
  for (const r of rows) {
    const tr = el("tr");
    tr.append(
      el("td", String(r.market || "").toUpperCase()),
      el("td", r.batch_id || ""),
      el("td", r.status || ""),
      el("td", r.code || "—"),
      el("td", formatUtc(r.updated_at))
    );
    tbody.append(tr);
  }
}

function addCandidate(cand) {
  if (!currentUser) return;
  const maxW = currentUser.limits.max_watchlist;
  if (draftWatchlist.some((x) => x.market === cand.market && x.symbol === cand.symbol)) {
    flash(cand.symbol + " 已在自选列表中。", true);
    return;
  }
  if (draftWatchlist.length >= maxW) {
    flash("当前套餐最多收藏 " + maxW + " 只股票，请先移除部分标的。", true);
    return;
  }
  draftWatchlist.push({
    market: cand.market,
    symbol: cand.symbol,
    name: cand.name || cand.symbol,
    urgent: false,
    spotlight: false,
  });
  watchlistDirty = true;
  $("searchResults").replaceChildren();
  $("stockQuery").value = "";
  flash("");
  renderWatchlistTable();
}

async function doRedeem(code, subCode) {
  const res = await postJson("/api/redeem", { code, sub_code: subCode || "" });
  flash(res.message);
  renderWorkspace(res.subscriber);
  switchTab("workspace");
}

async function doLogin(subCode) {
  const res = await postJson("/api/login", { sub_code: subCode });
  flash("");
  renderWorkspace(res.subscriber);
  switchTab("workspace");
}

async function loadAdminOverview() {
  const res = await postJson("/api/admin/overview", {}, adminToken);
  $("tabAdmin").hidden = false;
  $("adminAuthCard").hidden = true;
  $("adminBody").hidden = false;
  sessionStorage.setItem("autopush-admin-token", adminToken);

  const st = res.stats || {};
  const statsGrid = $("adminStatsGrid");
  statsGrid.replaceChildren(
    statBox(st.total_users ?? 0, "总订阅用户"),
    statBox(st.active_basic_9_9 ?? 0, "9.9 元有效用户"),
    statBox(st.active_pro_19_9 ?? 0, "19.9 元有效用户"),
    statBox("¥" + (st.est_mrr_cny ?? 0), "有效月收估算 (MRR)"),
    statBox(st.unused_redeem_codes ?? 0, "未兑换卡密数")
  );

  const topDiv = $("adminTopWatched");
  topDiv.replaceChildren();
  const topList = st.top_watched || [];
  if (!topList.length) {
    topDiv.append(el("p", "暂无有效自选数据", "muted"));
  } else {
    const ul = el("ul");
    for (const row of topList) {
      ul.append(el("li", String(row.market).toUpperCase() + " · " + row.symbol + "（" + row.cnt + " 人关注）"));
    }
    topDiv.append(ul);
  }

  const hbDiv = $("adminHeartbeats");
  hbDiv.replaceChildren();
  const hbs = st.heartbeats || [];
  if (!hbs.length) {
    hbDiv.append(el("p", "暂无运行心跳记录", "muted"));
  } else {
    const ul = el("ul");
    for (const h of hbs) {
      ul.append(el("li", h.runner_role + " / " + h.market + " · " + h.batch_id + " (" + h.status + ") @ " + formatUtc(h.updated_at)));
    }
    hbDiv.append(ul);
  }

  const cBody = $("adminCodesRows");
  cBody.replaceChildren();
  for (const c of res.codes || []) {
    const tr = el("tr");
    tr.append(
      el("td", c.code),
      el("td", c.plan),
      el("td", c.days + " 天"),
      el("td", c.used_by ? "已使用" : "未兑换"),
      el("td", c.used_by_sub_code || "—"),
      el("td", formatUtc(c.created_at))
    );
    cBody.append(tr);
  }

  const uBody = $("adminUsersRows");
  uBody.replaceChildren();
  for (const u of res.users || []) {
    const tr = el("tr");
    const opTd = el("td");
    const toggleBtn = el("button", u.status === "paused" ? "恢复" : "暂停");
    toggleBtn.type = "button";
    toggleBtn.onclick = async () => {
      try {
        const nextStatus = u.status === "paused" ? "active" : "paused";
        const upd = await postJson("/api/admin/user-status", { sub_code: u.sub_code, status: nextStatus }, adminToken);
        flash(upd.message);
        await loadAdminOverview();
      } catch (err) {
        flash(err.message, true);
      }
    };
    const openBtn = el("button", "进工作台");
    openBtn.type = "button";
    openBtn.onclick = async () => {
      try {
        await doLogin(u.sub_code);
      } catch (err) {
        flash(err.message, true);
      }
    };
    opTd.append(toggleBtn, document.createTextNode(" "), openBtn);

    tr.append(
      el("td", u.sub_code),
      el("td", u.plan),
      el("td", u.status),
      el("td", u.channel_configured ? (u.channel_type || "已绑定") : "未绑定"),
      el("td", u.watchlist_count + " / 预警 " + u.urgent_count),
      el("td", formatUtc(u.expires_at)),
      opTd
    );
    uBody.append(tr);
  }
}

function statBox(val, label) {
  const box = el("div", null, "stat-box");
  box.append(el("div", String(val), "num"), el("div", label, "lbl"));
  return box;
}

// Event Bindings
$("tabAuth").onclick = () => switchTab("auth");
$("tabWorkspace").onclick = () => { if (currentUser) switchTab("workspace"); };
$("tabAdmin").onclick = () => {
  switchTab("admin");
  if (adminToken) loadAdminOverview().catch((err) => flash(err.message, true));
};
$("btnFooterAdmin").onclick = () => {
  $("tabAdmin").hidden = false;
  switchTab("admin");
  if (adminToken) loadAdminOverview().catch((err) => flash(err.message, true));
};

$("btnRedeem").onclick = async () => {
  try {
    await doRedeem($("redeemCode").value.trim(), $("renewSubCode").value.trim());
    $("redeemCode").value = "";
  } catch (err) {
    flash(err.message, true);
  }
};

$("btnLogin").onclick = async () => {
  try {
    await doLogin($("loginSubCode").value.trim());
  } catch (err) {
    flash(err.message, true);
  }
};

$("btnLogout").onclick = () => {
  currentUser = null;
  sessionStorage.removeItem("autopush-sub-code");
  $("tabWorkspace").hidden = true;
  switchTab("auth");
  flash("");
};

$("btnToggleRenew").onclick = () => {
  $("inlineRenewBox").hidden = !$("inlineRenewBox").hidden;
};

$("btnInlineRedeem").onclick = async () => {
  if (!currentUser) return;
  try {
    await doRedeem($("inlineRenewCode").value.trim(), currentUser.sub_code);
    $("inlineRenewCode").value = "";
    $("inlineRenewBox").hidden = true;
  } catch (err) {
    flash(err.message, true);
  }
};

$("btnTogglePause").onclick = async () => {
  if (!currentUser) return;
  try {
    const res = await postJson("/api/status", {
      sub_code: currentUser.sub_code,
      paused: currentUser.status !== "paused",
    });
    flash(res.message);
    renderWorkspace(res.subscriber);
  } catch (err) {
    flash(err.message, true);
  }
};

for (const radio of document.querySelectorAll('input[name="channelType"]')) {
  radio.onchange = () => {
    $("channelGuide").textContent = CHANNEL_GUIDES[radio.value] || "";
  };
}

function selectedChannelType() {
  const checked = document.querySelector('input[name="channelType"]:checked');
  return checked ? checked.value : "feishu";
}

$("btnSaveChannel").onclick = async () => {
  if (!currentUser) return;
  try {
    const res = await postJson("/api/channel", {
      sub_code: currentUser.sub_code,
      channel_type: selectedChannelType(),
      channel_target: $("channelTarget").value.trim(),
    });
    flash(res.message);
    renderWorkspace(res.subscriber);
  } catch (err) {
    flash(err.message, true);
  }
};

$("btnTestPush").onclick = async () => {
  if (!currentUser) return;
  try {
    const res = await postJson("/api/test-push", {
      sub_code: currentUser.sub_code,
      channel_type: selectedChannelType(),
      channel_target: $("channelTarget").value.trim(),
    });
    flash(res.message, !res.ok);
  } catch (err) {
    flash(err.message, true);
  }
};

$("searchMarketUs").onclick = () => {
  searchMarket = "us";
  $("searchMarketUs").setAttribute("aria-pressed", "true");
  $("searchMarketCn").setAttribute("aria-pressed", "false");
  $("searchResults").replaceChildren();
};

$("searchMarketCn").onclick = () => {
  searchMarket = "cn";
  $("searchMarketUs").setAttribute("aria-pressed", "false");
  $("searchMarketCn").setAttribute("aria-pressed", "true");
  $("searchResults").replaceChildren();
};

async function runStockSearch() {
  const q = $("stockQuery").value.trim();
  if (!q) {
    flash("请输入代码或公司名称。", true);
    return;
  }
  try {
    const res = await postJson("/api/search-stocks", { market: searchMarket, query: q });
    if (res.warning) flash(res.warning);
    const box = $("searchResults");
    box.replaceChildren();
    if (!res.results.length) {
      box.append(el("p", "未找到匹配证券，请核对代码（A股6位数字，美股标准Ticker）。", "muted"));
      return;
    }
    for (const cand of res.results) {
      const row = el("div", null, "search-item");
      const label = [cand.symbol, cand.name !== cand.symbol ? cand.name : "", cand.exchange, cand.kind].filter(Boolean).join(" · ");
      row.append(el("span", label));
      const addBtn = el("button", "加入自选");
      addBtn.type = "button";
      addBtn.onclick = () => addCandidate(cand);
      row.append(addBtn);
      box.append(row);
    }
  } catch (err) {
    flash(err.message, true);
  }
}

$("btnSearchStock").onclick = runStockSearch;
$("stockQuery").onkeydown = (evt) => {
  if (evt.key === "Enter") {
    evt.preventDefault();
    runStockSearch();
  }
};

$("btnSaveWatchlist").onclick = async () => {
  if (!currentUser) return;
  try {
    const res = await postJson("/api/watchlist", {
      sub_code: currentUser.sub_code,
      items: draftWatchlist,
    });
    flash(res.message);
    renderWorkspace(res.subscriber);
  } catch (err) {
    flash(err.message, true);
  }
};

$("btnRefreshUser").onclick = async () => {
  if (!currentUser) return;
  try {
    await doLogin(currentUser.sub_code);
    flash("状态已刷新");
  } catch (err) {
    flash(err.message, true);
  }
};

$("btnAdminUnlock").onclick = async () => {
  adminToken = $("adminTokenInput").value.trim();
  if (!adminToken) {
    flash("请输入管理员口令", true);
    return;
  }
  try {
    await loadAdminOverview();
    flash("");
  } catch (err) {
    adminToken = "";
    flash(err.message, true);
  }
};

$("btnAdminRefresh").onclick = () => loadAdminOverview().catch((err) => flash(err.message, true));

$("btnAdminLock").onclick = () => {
  adminToken = "";
  sessionStorage.removeItem("autopush-admin-token");
  $("adminBody").hidden = true;
  $("adminAuthCard").hidden = false;
  $("adminTokenInput").value = "";
};

$("btnGenCodes").onclick = async () => {
  try {
    const res = await postJson("/api/admin/gen-codes", {
      plan: $("genPlan").value,
      days: Number($("genDays").value),
      count: Number($("genCount").value),
    }, adminToken);
    generatedCodes = res.codes || [];
    $("generatedCodesBox").value = generatedCodes.join("\n");
    $("generatedCodesBox").hidden = !generatedCodes.length;
    $("btnCopyCodes").hidden = !generatedCodes.length;
    flash(res.message);
    await loadAdminOverview();
  } catch (err) {
    flash(err.message, true);
  }
};

$("btnCopyCodes").onclick = async () => {
  if (!generatedCodes.length) return;
  try {
    await navigator.clipboard.writeText(generatedCodes.join("\n"));
    flash("已复制全部 " + generatedCodes.length + " 张卡密到剪贴板");
  } catch {
    $("generatedCodesBox").select();
    flash("请手动全选复制文本框中的卡密");
  }
};

// Bootstrap from URL fragment (#admin=... or #sub=...) or sessionStorage
(function init() {
  const hash = location.hash.slice(1);
  if (hash) {
    const params = new URLSearchParams(hash);
    if (params.get("admin")) {
      adminToken = params.get("admin");
      sessionStorage.setItem("autopush-admin-token", adminToken);
    }
    if (params.get("sub")) {
      sessionStorage.setItem("autopush-sub-code", params.get("sub"));
    }
    history.replaceState(null, "", location.pathname);
  } else {
    adminToken = sessionStorage.getItem("autopush-admin-token") || "";
  }

  const savedSub = sessionStorage.getItem("autopush-sub-code");
  if (adminToken) {
    switchTab("admin");
    loadAdminOverview().catch(() => {
      adminToken = "";
      sessionStorage.removeItem("autopush-admin-token");
    });
  } else if (savedSub) {
    doLogin(savedSub).catch(() => {
      sessionStorage.removeItem("autopush-sub-code");
    });
  }
})();
