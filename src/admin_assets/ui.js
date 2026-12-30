"use strict";
const $ = (id) => document.getElementById(id);
const token = location.hash.slice(1) || sessionStorage.getItem("admin-auth");
if (location.hash) {
  sessionStorage.setItem("admin-auth", token);
  history.replaceState(null, "", location.pathname);
}
let market = "cn";
let model;
let busy = false;
let options = [];

function element(tag, text) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  return node;
}
function message(text, error = false) {
  $("message").textContent = text;
  $("message").className = error ? "error" : "";
}
async function api(route, payload = {}) {
  const response = await fetch("/api/" + route, {
    method: "POST",
    headers: {"Content-Type": "application/json", Authorization: "Bearer " + token},
    body: JSON.stringify({market, ...payload}),
  });
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || "请求失败");
  return data;
}
async function run(fn) {
  if (busy) return;
  busy = true;
  document.querySelector("main").inert = true;
  try { await fn(); }
  catch (err) { message(err.message, true); }
  finally { busy = false; document.querySelector("main").inert = false; }
}
function stamp(value) {
  return value ? new Date(value).toLocaleString("zh-CN", {hour12: false}) : "";
}
function render() {
  const pref = model.preferences;
  $("start").value = pref.quiet_hours?.start || "";
  $("end").value = pref.quiet_hours?.end || "";
  $("gap").value = pref.group_minutes ?? 15;
  previewRoute();
  const filter = $("filter").value.trim().toUpperCase();
  const proxy = new Set(model.proxies);
  $("spotHd").hidden = market !== "us";
  $("rows").replaceChildren();
  for (const r of model.rows) {
    if (!(r.symbol + r.name).toUpperCase().includes(filter)) continue;
    const tr = element("tr");
    const stock = element("td", r.symbol);
    stock.append(element("small", [r.name !== r.symbol && r.name, r.exchange].filter(Boolean).join(" · ")));
    tr.append(stock, element("td", [r.enabled ? "核心自选" : "已暂停", proxy.has(r.symbol) ? "指数代理" : ""].filter(Boolean).join(" / ")));
    for (const [flag, label] of [["enabled","监控"],["urgent","紧急提醒"],["spotlight","重点画像"]]) {
      if (flag === "spotlight" && market !== "us") continue;
      const td = element("td"), box = element("input");
      box.type = "checkbox";
      box.setAttribute("aria-label", r.symbol + " " + label);
      box.checked = r[flag];
      box.disabled = flag !== "enabled" && !r.enabled;
      box.onchange = () => run(async () => {
        try { await edit("update", {symbol:r.symbol, flag, value:box.checked}); }
        finally { render(); }
      });
      td.append(box); tr.append(td);
    }
    const cell = element("td"), remove = element("button","移出");
    remove.onclick = () => run(() => edit("remove", {symbol:r.symbol}));
    cell.append(remove); tr.append(cell); $("rows").append(tr);
  }
  $("proxies").textContent = model.proxies.length ? "独立的指数代理名单：" + model.proxies.join("、") : "";
  $("rebase").hidden = !model.conflict;
  $("publish").disabled = model.offline || !model.dirty || model.conflict;
  $("search").disabled = $("refreshDirectory").disabled = $("refresh").disabled = model.offline;
  $("discard").disabled = !model.dirty && !model.conflict;
  $("version").textContent = [
    (model.offline ? "离线试用 · 仅本机草稿" : model.branch) + " · 配置 " + model.version.slice(0,12),
    model.scanned_at ? model.scan_location + "最近扫描 " + stamp(model.scanned_at) : "当前版本待扫描",
    model.conflict ? "远端配置已变化" : model.dirty ? "草稿待发布" : "",
  ].filter(Boolean).join("\n");
  $("history").replaceChildren(...model.history.map(line => element("li", line.replaceAll("\t", " · "))));
}
function previewRoute() {
  const start = $("start").value, end = $("end").value;
  $("route").textContent = (start && end ? start + "–" + end + " 只登记，暂缓快讯" : "未设完整静默区间") +
    " · 同组 " + $("gap").value + " 分钟内合并，修订除外。独立市场雷达另按其规则触发。";
}
for (const id of ["start","end","gap"]) $(id).oninput = previewRoute;
$("preferences").onclick = () => run(() => edit("preferences", {
  start:$("start").value, end:$("end").value, gap:$("gap").valueAsNumber
}));
function clearQuery() {
  options = [];
  $("candidates").replaceChildren();
  $("add").hidden = true;
  $("directory").textContent = "";
}
async function load(target) {
  const previous = market;
  market = target;
  try { model = await api("state"); }
  catch (err) { market = previous; throw err; }
  for (const tab of ["cn","us"]) $(tab).setAttribute("aria-pressed", tab === market ? "true" : "false");
  $("inputLabel").textContent = market === "cn" ? "输入六位代码或公司名，可粘贴多行" : "输入 Ticker 或公司名，可粘贴多行";
  $("terms").placeholder = market === "cn" ? "000001" : "AAPL、BRK.B";
  $("terms").value = ""; $("filter").value = "";
  message(""); clearQuery(); render();
}
async function edit(action, extra = {}) {
  model = await api("edit", {action, revision:model.revision, ...extra});
  clearQuery(); render();
  if (action === "publish") message("名单已发布。下次扫描使用新配置。");
  else if (action === "discard") message("已恢复远端名单。");
  else message("已保存本机草稿。");
}
async function search(quick = false) {
  const terms = $("terms").value.trim().split(/[,，、\n]+/).map(s=>s.trim()).filter(Boolean);
  if (!terms.length) { message("请输入代码或名称。"); return; }
  const res = await api("preview", {terms});
  clearQuery(); message(res.warning);
  $("directory").textContent = "目录更新 " + stamp(res.updated);
  for (const group of res.results) {
    const label = element("label", group.term + " · " + group.status);
    if (group.matches.length) {
      const select = element("select");
      const empty = element("option", "选择证券"); empty.value = ""; select.append(empty);
      for (const r of group.matches) {
        const text = [r.symbol,r.name,r.exchange,r.kind,r.cik && ("CIK " + r.cik), r.issuer_symbols && ("同发行人 " + r.issuer_symbols.slice(0,6).join(" / "))].filter(Boolean).join(" · ");
        const opt = element("option", text);
        opt.value = String(options.length);
        opt.disabled = model.rows.some(old => old.symbol === r.symbol);
        options.push(r); select.append(opt);
      }
      if (group.status === "可新增") select.selectedIndex = 1;
      label.append(select);
    }
    $("candidates").append(label);
  }
  $("add").hidden = !options.length;
  if (quick && res.results.length === 1 && res.results[0].status === "可新增") await add();
}
async function add() {
  const picks = Array.from($("candidates").querySelectorAll("select"))
    .filter(s => s.value !== "").map(s => options[Number(s.value)]);
  if (!picks.length) { message("请先选择待加入的证券。"); return; }
  await edit("add", {picks});
  $("terms").value = "";
}
$("cn").onclick = () => run(() => load("cn"));
$("us").onclick = () => run(() => load("us"));
$("terms").oninput = clearQuery;
$("terms").onkeydown = (evt) => {
  if (evt.key === "Enter" && !evt.shiftKey && !evt.isComposing) {
    evt.preventDefault(); run(() => search(true));
  }
};
$("search").onclick = () => run(() => search());
$("add").onclick = () => run(add);
$("refreshDirectory").onclick = () => run(async () => {
  const result = await api("preview", {terms:[], force:true});
  model = await api("state");
  clearQuery(); render(); message(result.warning || ("证券目录已更新 " + stamp(result.updated)));
});
$("filter").oninput = render;
$("refresh").onclick = () => run(async () => { model = await api("refresh"); render(); message("已读取远端配置和扫描回执。"); });
for (const action of ["restore","rebase","discard","publish"]) {
  $(action).onclick = () => run(async () => {
    if (action === "publish" && !confirm("将当前市场的名单发布到 origin/" + model.branch + "？")) return;
    if (action === "discard" && !confirm("放弃当前市场的本机草稿？")) return;
    if (action === "restore" && model.dirty && !confirm("用上次发布前的名单替换当前草稿？")) return;
    await edit(action);
  });
}
run(() => load("cn"));
