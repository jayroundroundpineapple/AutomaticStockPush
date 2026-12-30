"use strict";
const $ = id => document.getElementById(id);
const token = location.hash.slice(1) || sessionStorage.getItem("admin-auth");
if (location.hash) {
  sessionStorage.setItem("admin-auth", token);
  history.replaceState(null, "", location.pathname);
}
const icons = [
  "M3 4h7v7H3z M14 4h7v4h-7z M3 15h7v5H3z M14 12h7v8h-7z",
  "M10 3a9 9 0 1 0 11 11H10z M14 3v7h7a9 9 0 0 0-7-7Z",
  "M3 19h18 M4 15l5-7 5 4 6-9 M15 3h5v5",
  "M5 3h14v18H5z M9 8h6 M9 12h6 M9 16h3",
  "M2 12h5l3-8 4 16 3-8h5",
  "M4 6h7 M15 6h5 M4 12h3 M11 12h9 M4 18h9 M17 18h3 M11 4h4v4h-4z M7 10h4v4H7z M13 16h4v4h-4z"
];
document.querySelectorAll("nav>*").forEach((n,i) => n.insertAdjacentHTML("afterbegin",
  '<svg aria-hidden="true" width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round" stroke-linecap="round"><path d="'+icons[i]+'"/></svg>'));
const esc = x => String(x ?? "").replace(/[&<>"']/g, ch => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"})[ch]);
const market = m => m === "cn" ? "A 股" : "美股";
const knownTime = t => t ? new Date(t).toLocaleString("zh-CN", {timeZone:"Asia/Shanghai",hour12:false}) : "未知";
const tag = (text, cls="") => '<i class="tag '+cls+'">'+esc(text)+'</i>';
const empty = text => '<div class="empty">'+esc(text)+'</div>';
const metric = (label, value, foot, extra="") => '<div class="metric"><div class="metricHead">'+esc(label)+'</div><b>'+esc(value)+'</b><small>'+esc(foot)+'</small>'+extra+'</div>';
const facts = pairs => "<dl>"+pairs.map(([k,v]) => "<dt>"+esc(k)+"</dt><dd>"+esc(v ?? "未知")+"</dd>").join("")+"</dl>";
const table = (head, rows) => '<div class="scroll"><table><thead><tr>'+head.map(h=>"<th>"+esc(h)+"</th>").join("")+'</tr></thead><tbody>'+rows.map(r=>"<tr>"+r.map(c=>"<td>"+c+"</td>").join("")+"</tr>").join("")+'</tbody></table></div>';
const statuses = {accepted:"渠道受理",confirmed:"已确认",expired:"已过期",unknown:"待核对",retry:"待重试",failed:"失败",unconfigured:"未配置",pending:"待发",sending:"发送中"};
let data, items, asOf = "", scope = "all", limit = 35, upload, timer, serial=0;
function notify(message) {
  clearTimeout(timer);
  (document.querySelector("dialog[open]") || document.body).append($("toast"));
  $("toast").textContent = message;
  $("toast").hidden = false;
  timer = setTimeout(() => $("toast").hidden = true, 4200);
}
function run(fn) {
  return async event => {
    event?.preventDefault();
    const target = event?.currentTarget;
    const form = target?.tagName === "FORM";
    if (form && target.hasAttribute("aria-busy")) return;
    if (form) target.setAttribute("aria-busy", "true");
    if (target?.tagName === "BUTTON") target.disabled = true;
    try { await fn(event); }
    catch (e) { notify(e.message); }
    finally {
      if (form) target.removeAttribute("aria-busy");
      if (target?.tagName === "BUTTON") target.disabled = false;
    }
  };
}
async function api(action, extra={}) {
  const response = await fetch("/api/research", {
    method:"POST", headers:{"Content-Type":"application/json", Authorization:"Bearer "+token},
    body:JSON.stringify({market:"cn", version:data?.version, action, ...extra})
  });
  const result = await response.json();
  if (!response.ok) throw Error(result.error || "暂时无法读取，请刷新");
  return result;
}
async function load() {
  const id = ++serial;
  const next = await api("feed");
  const replay = $("asOf").value;
  const history = replay ? await api("feed", {asOf:replay}) : null;
  if (id !== serial) return;
  data = next;
  asOf = replay;
  items = (history || data).items;
  $("asOf").max = data.today;
  $("resetDate").hidden = !asOf;
  $("clock").textContent = data.today.replaceAll("-"," / ")+"　·　本机归档";
  $("message").textContent = (history || data).errors.join(" · ");
  renderFeed();
  renderPortfolio();
  renderNotes();
  renderHealth();
}
// A quick note can follow a rating before its response arrives. Refresh the
// version between writes in this tab. Never retry a conflicting server write.
let pending = Promise.resolve();
function enqueue(operation) {
  const result = pending.then(operation);
  pending = result.catch(()=>{});
  return result;
}
function change(action, extra) {
  return enqueue(async()=>{
    await api(action,extra);
    await load();
  });
}
function tab(name) {
  document.querySelectorAll("main>section").forEach(s => s.hidden = s.id !== name);
  document.querySelectorAll("nav button").forEach(b => {
    b.setAttribute("aria-pressed",String(b.dataset.tab === name));
    if (b.dataset.tab === name) $("title").textContent = b.textContent;
  });
  window.scrollTo(0,0);
}
function trend(rows, end) {
  const counts = {};
  rows.forEach(r => counts[r.day] = (counts[r.day] || 0)+1);
  const series = Array.from({length:7},(_,i)=>counts[new Date(Date.parse(end)+(i-6)*86400000).toISOString().slice(0,10)] || 0);
  const high = Math.max(1,...series);
  return '<svg viewBox="0 0 100 38" role="img" aria-label="七天新增分布"><title>近七天新增 '+series.join("、")+'</title>'+
    series.map((n,i)=>'<rect rx="2" x="'+i*14+'" y="'+(37-Math.max(2,34*n/high))+'" width="9" height="'+Math.max(2,34*n/high)+'" fill="'+(i===6?"#00796c":"#8bcebc")+'"/>').join("")+'</svg>';
}
function renderFeed() {
  if (!data) return;
  const end = asOf || data.today;
  const days = Number($("days").value);
  const from = days ? new Date(Date.parse(end)-(days-1)*86400000).toISOString().slice(0,10) : "";
  const all = items.filter(e=>e.day >= from && e.day <= end && (!$("market").value || e.market === $("market").value));
  const mine = all.filter(e=>e.watch || e.held);
  const due = data.notes.filter(n=>n.due && n.due<=data.today && !n.reviewed);
  $("overview").innerHTML = metric("关注变化",mine.length,"持仓与自选",trend(items.filter(r=>r.watch||r.held),end))+
    metric("风险事件",all.filter(r=>r.risk).length,"所选市场与时段")+
    metric("待复查",due.length,"截至今天");
  const missing = Object.entries(data.scans).filter(([m,s])=>(!$("market").value || $("market").value===m) && (!s.matched || !s.total || s.verified < s.total));
  const outside = data.portfolio.rows.filter(r=>!data.routes[r.key] && (!$("market").value || $("market").value===r.market)).length;
  const banner = asOf ? "回放截至 "+asOf+" 23:59 北京时间，仅显示当时可见的修订。持仓、自选、已读按当前状态标注。" :
    missing.length ? missing.map(([m])=>market(m)).join("、")+" 的最近报价覆盖尚未核实。未找到事件不代表没有异动。" :
    "交易所当地今天最近一轮自选报价已核验。全日覆盖与公告来源请逐项检查。";
  $("gaps").innerHTML = '<div class="notice"><span>'+(!asOf&&outside?outside+" 只持仓未在自选扫描名单。":"")+esc(banner)+'</span><button id="check">查看覆盖 →</button></div>';
  $("check").onclick = ()=>tab("health");
  const q=$("query").value.trim().toUpperCase();
  const selected=all.filter(e=>({all:true,mine:e.watch||e.held,risk:e.risk,new:e.revision>1,unread:!e.read})[scope] &&
    (!q || [e.symbol,e.name,e.source,e.sourceLabel,e.label,e.actor].join(" ").toUpperCase().includes(q)));
  if ($("sort").value==="time") selected.sort((a,b)=>b.known.localeCompare(a.known));
  $("result").textContent = (from ? from+" 至 " : "截至 ")+end+"　·　"+selected.length+" 条，按首次可见时间筛选";
  $("list").innerHTML = selected.slice(0,limit).map(e=>
    '<button class="event '+(e.read?"read":"")+'" data-event="'+esc(e.id)+'"><span><strong>'+
    (e.held?tag("持仓"):e.watch?tag("自选","alt"):"")+esc(e.symbol||market(e.market))+'</strong><small>'+esc(e.name||market(e.market))+'</small></span>'+
    '<span><strong>'+(e.risk?tag("风险","warn"):"")+(e.revision>1?tag("修订 "+e.revision,"alt"):"")+esc(e.label)+'</strong>'+
    (e.excerpt?'<small class="excerpt">'+esc((e.event?"事件 "+e.event+" · ":"")+e.excerpt)+'</small>':"")+'<small>'+
    esc([market(e.market),e.sourceLabel,e.actor!==e.name?e.actor:""].filter(Boolean).join(" · "))+'</small></span><span class="right">收录 '+esc(e.day)+'<small>'+
    (e.read?"已读":"未读")+' · '+(e.url?"有原文":"待核验")+'</small></span><span class="flag">›</span></button>').join("") ||
    empty("当前范围没有符合条件的归档，可调整筛选或检查覆盖。");
  $("more").hidden=selected.length<=limit;
}
function renderHealth() {
  $("indices").innerHTML = data.dca.map(d=>'<div class="sheet pad"><div class="spread"><h2>'+esc(d.name)+'</h2>'+
    (d.valid?tag("收盘日期相符"):tag("仅历史 · 待核验","warn"))+'</div><div class="tileNumber">'+
    (d.dd==null?"—":esc(d.dd)+"%　L"+esc(d.level))+'</div><small>'+esc(d.key)+" · "+esc(d.day||"无收盘数据")+
    " · "+esc({"1y":"一年","3m":"三个月","6m":"半年","1m":"一个月","ath":"缓存期"}[d.anchor]||d.anchor)+"回撤"+
    (d.required?" · 同口径收盘数据 "+esc(d.sampleCount)+"/"+esc(d.required)+" 条":"")+"</small>"+
    facts([["最高已提醒档",d.alerted==null?"未登记":"L"+d.alerted],["进入该档",d.entered||"暂无记录"],
      ["趋势变化",({CROSSED_ABOVE:"收复 MA200",CROSSED_BELOW:"跌破 MA200"})[d.trend]||"未记录穿越"],
      ["下一次核对",d.valid?((d.next?"回撤达 "+d.next+"%":"已达最高档")+"，回撤低于 "+d.reset+"% 时重置"):"等待有效数据"]])+'</div>').join("");
  $("healthView").innerHTML = '<div class="tiles">'+Object.entries(data.scans).map(([m,s])=>'<div class="sheet pad"><h2>'+market(m)+
    ' · 最近一次扫描</h2>'+facts([["本机回执",knownTime(s.at)],["当前配置",s.matched?"版本相符":"版本未核实"],
    ["当地今日报价",s.total?s.verified+" / "+s.total+" 只自选":"无启用的自选"],["最近任务",s.mode||"旧版回执"]])+
    '<ul>'+Object.entries(s.sources).map(([k,v])=>"<li>"+esc(k+" · "+v)+"</li>").join("")+
    s.notes.map(n=>"<li>"+esc(n)+"</li>").join("")+'</ul></div>').join("")+'</div><div class="sheet pad"><h2>历史投递 · 按渠道分片</h2>'+
    '<p class="hint">平台受理不代表用户已读。未知状态须先核对，工作台不会自动重发。单条事件的渠道结果请在详情查看。</p>'+
    facts(Object.entries(data.receipts).map(([k,v])=>[statuses[k]||k,v]))+'</div>';
}
async function detail(id) {
  const historic = !$("feed").hidden ? asOf : "";
  const res = await api("detail",{id,asOf:historic});
  const r=res.item;
  const note=data.notes.filter(n=>n.key===r.key).at(-1);
  const old=res.previous;
  const filed = /^\d{4}-\d{2}-\d{2}$/.test(r.filed) ? r.filed+"（仅日期）" :
    r.filed?.includes("T") && !isNaN(Date.parse(r.filed)) ? knownTime(r.filed) : r.filed||"未披露";
  const labels={label:"类别",summary:"摘要",event:"发生日",filed:"披露时间",evidence:"证据"};
  $("articleTitle").textContent = [r.symbol,r.name].filter((v,i,a)=>v&&a.indexOf(v)===i).join(" · ")||market(r.market);
  const receipts = Object.entries(res.receipts||{}).map(([k,v])=>[k==="fast"?"快讯":"日报",
    v.map(p=>p.channel+" · "+(statuses[p.status]||p.status)).join("，")||"无分片凭证"]);
  $("detail").innerHTML='<div class="pad">'+tag(market(r.market))+(r.risk?tag("风险","warn"):"")+tag("第 "+r.revision+" 版","alt")+
    '<h3 class="detailTitle">'+esc(r.label)+'</h3><p>'+esc(r.summary.replaceAll("**","").replaceAll(String.fromCharCode(96),""))+'</p>'+
    '<div class="row">'+(r.url?'<a class="primary" href="'+esc(r.url)+'" target="_blank" rel="noopener noreferrer">打开原文 ↗</a>':tag("无原文链接","warn"))+
    '<button id="mark">'+(res.read?"标为未读":"标为已读")+'</button><button id="writeNote">记下观察</button></div>'+
    facts([["来源",r.sourceLabel],["相关方",r.actor||"未提供"],["事件日期",r.event||"未披露"],["披露时间",filed],["首次发现",knownTime(r.first)],
      ["排序依据",(data.portfolio.rows.some(p=>p.key===r.key)?"持仓 · ":"")+(r.key in data.watch?"自选 · ":"")+(r.risk?"风险 · ":"")+"规则分 "+r.score]])+
    (old?'<div class="block"><b>相对上一版　'+esc(res.changed.map(k=>labels[k]).join("、"))+'</b><p>'+esc(old.label+" · "+old.summary)+'</p></div>':"")+
    (historic?'<p class="hint">历史回放不展示未来的投递、规则和笔记。</p>':'<div class="block"><b>按当前本机规则预览</b><p>'+esc(res.route)+'</p>'+facts(receipts)+'</div>')+
    '<details><summary>原始证据字段</summary><pre>'+esc(JSON.stringify(r.evidence,null,2))+'</pre></details>'+
    '<details><summary>同一证券的历史记录（'+res.timeline.length+'）</summary>'+res.timeline.map(t=>'<button class="link" data-event="'+esc(t.id)+'">'+esc((t.filed||t.day)+" · "+t.label+" · v"+t.revision)+'</button>').join("")+'</details>'+
    '<div class="row">反馈 '+["有用","重复","错警","漏警"].map(k=>'<button class="'+(data.ratings[id]?.rating===k?"primary":"")+'" data-rate="'+k+'">'+k+'</button>').join("")+'</div>'+
    (!historic&&data.reasons[r.key]?'<div class="block"><b>关注理由</b><p>'+esc(data.reasons[r.key])+'</p></div>':"")+
    (note&&!historic?'<div class="block"><b>上次观察</b><p>'+esc(note.text)+'</p><p>'+esc(note.counter)+'</p></div>':"")+
    '<form id="note"><h3>新增研究记录</h3><label>为什么关注<textarea id="reason" name="text" maxlength="1500" rows="3" required></textarea></label>'+
    '<label>什么事实会改变判断<textarea name="counter" maxlength="1500" rows="2"></textarea></label>'+
    '<div class="spread"><label>复查日期 <input type="date" name="due"></label><button class="primary">保存到本机</button></div></form></div>';
  $("mark").onclick=run(async()=>{await change("read",{id});$("article").close();});
  $("writeNote").onclick=()=>$("reason").focus();
  $("note").onsubmit=run(async()=>{await change("note",{id,...Object.fromEntries(new FormData($("note")))});$("article").close();notify("已加入研究复盘");});
  document.querySelectorAll("[data-rate]").forEach(b=>b.onclick=run(async()=>{
    await change("rate",{id,rating:b.dataset.rate});
    if (b.isConnected) document.querySelectorAll("[data-rate]").forEach(a=>a.classList.toggle("primary",a===b));
  }));
  if (!$("article").open) $("article").showModal();
  $("article").scrollTop=0;
}

function renderNotes() {
  $("journal").innerHTML=[...data.notes].reverse().map(n=>
    '<div class="journal"><div class="spread"><h3>'+esc(n.key+" · "+n.title)+'</h3>'+
    (n.reviewed?tag("已复查"):n.due?tag(n.due+" 复查",n.due<=data.today?"warn":""):"")+'</div><p>'+esc(n.text)+'</p>'+
    (n.counter?'<p class="muted">反证条件　'+esc(n.counter)+'</p>':"")+'<div class="row"><small>'+esc(knownTime(n.created))+
    '</small><button data-event="'+esc(n.event)+'">查看当时证据</button>'+(n.reviewed?"":'<button data-review="'+esc(n.id)+'">完成复查</button>')+'</div></div>').join("") ||
    empty("在事件详情中记录观察理由、反证条件和复查日期。");
  const counts=Object.entries(data.feedback);
  $("scores").innerHTML=counts.length?table(["来源","有用","重复","错警","漏警","有用率"],counts.map(([s,v])=>
    [esc(s),v.有用||0,v.重复||0,v.错警||0,v.漏警||0,Math.round(100*(v.有用||0)/Object.values(v).reduce((a,b)=>a+b,0))+"%"])):empty("暂无反馈");
  const selected=$("sources").value;
  $("sources").replaceChildren(new Option("全部来源",""), ...Array.from(new Set(data.items.map(e=>e.source))).sort().map(s=>new Option(s,s)));
  $("sources").value=selected;
  const kinds={RISK:"风险",OPPORTUNITY:"机会",WATCHLIST_INFO:"自选信息",CONSENSUS:"共识"};
  const active=$("kinds").value;
  $("kinds").replaceChildren(new Option("全部事件类型",""), ...Array.from(new Set(data.items.map(e=>e.kind).filter(Boolean))).sort().map(k=>new Option(kinds[k]||k,k)));
  $("kinds").value=active;
  $("comparison").replaceChildren();
}
$("compare").elements.exchange.onchange=()=>{$("compare").elements.benchmark.value=$("compare").elements.exchange.value==="cn"?"000300":"VOO";};
$("compare").onsubmit=run(async()=>{
  const rows=await api("compare",Object.fromEntries(new FormData($("compare"))));
  $("comparison").innerHTML=table(["窗口","可用","缺失","最低（百分点）","中位数","最高"],
    rows.map(r=>["T+"+r.days,r.count,r.missing,...[r.low,r.median,r.high].map(x=>x==null?"—":x.toFixed(2))]));
});
function renderPortfolio() {
  const p=data.portfolio;
  $("balances").innerHTML=metric("持仓数量",p.rows.length,p.excluded+" 只未计入估值")+
    ["CNY","USD"].map(c=>metric(c+" 市值",p.totals[c]||"—","按本机已核对价格")).join("");
  $("holdings").innerHTML=p.rows.length?table(["证券","分组","数量","单位成本","成本合计","市值 / 收盘日","管理"],p.rows.map(r=>
    [esc(r.key),esc(r.group),esc(r.quantity),esc(r.cost+" "+r.currency),esc(r.principal),
    r.value?esc(r.value+" · "+r.day):tag("缺少有效收盘","warn"),
    '<button data-find="'+esc(r.key)+'">查事件</button> <button data-remove="'+esc(r.key)+'">移除</button>'])):empty("尚未录入持仓。只使用自选也可以查阅全部事件。");
  const keys=[...new Set([...p.rows.map(r=>r.key),...Object.keys(data.routes),...Object.keys(data.reasons)])];
  $("routes").innerHTML=keys.length?table(["证券","报价","提醒范围","关注理由","操作"],keys.map(key=>{
    const route=data.routes[key];
    return [esc(key),route?.verified?tag("已核验"):tag("待核验","warn"),
      route?(route.fast?"日报与快讯":"仅日报"):"未加入自选",esc(data.reasons[key]||"—"),
      '<button data-focus="'+esc(key)+'">编辑理由</button>'];
  })):empty("可先添加自选或录入持仓。");
  $("undo").hidden=!data.undo;
  $("local").textContent="本机保存了 "+data.prices+" 条历史价格。导出包含持仓、价格、笔记及反馈，请妥善保管。";
}
const csvHeaders={positions:"market,symbol,quantity,cost,currency,group",prices:"market,symbol,date,close,currency,basis"};
function download(content,name,type) {
  const file=URL.createObjectURL(new Blob([content],{type}));
  const a=document.createElement("a");
  a.href=file;
  a.download=name;
  a.click();
  setTimeout(()=>URL.revokeObjectURL(file),1000);
}
function invalidate() {
  upload=null;
  $("commit").hidden=$("verify").hidden=true;
  $("sample").replaceChildren();
  $("ack").checked=false;
}
function format() {
  invalidate();
  const kind=$("kind").value;
  $("format").textContent=csvHeaders[kind]+"　·　UTF-8，市场 cn / us，币种 CNY / USD。"+
    (kind==="prices"?"日期 YYYY-MM-DD，未复权 raw / 复权 adjusted。":"数量、单位成本和分组。");
}
function openImport(manual) {
  $("kind").value="positions";
  $("entry").reset();
  $("file").value="";
  $("entry").hidden=!manual;
  $("fileBox").hidden=manual;
  $("uploadTitle").textContent=manual?"录入持仓":"导入本机 CSV";
  format();
  $("uploader").showModal();
}
$("preview").onclick=run(async()=>{
  invalidate();
  const kind=$("kind").value;
  let csv;
  if (!$("entry").hidden) {
    if (!$("entry").reportValidity()) return;
    const v=Object.fromEntries(new FormData($("entry")));
    csv=csvHeaders.positions+"\n"+[v.market,v.symbol,v.quantity,v.cost,v.market==="cn"?"CNY":"USD",v.group].map(s=>'"'+s.replaceAll('"','""')+'"').join(",");
  } else {
    const file=$("file").files[0];
    if (!file || file.size>1500000) throw Error("请选择不超过 1.5 MB 的 CSV");
    csv=await file.text();
  }
  const result=await api("preview",{csv,kind});
  upload={csv,kind,token:result.token};
  $("sample").innerHTML='<b>共 '+result.count+' 条 · 新增 '+(result.count-result.replace)+' 条 · 覆盖 '+result.replace+' 条</b>'+
    table(csvHeaders[kind].split(","),result.sample.map(row=>csvHeaders[kind].split(",").map(k=>esc(row[k]))))+
    (result.unknown.length?'<p class="danger">本机自选和账本中未找到　'+esc(result.unknown.join("、"))+'</p>':"");
  $("verify").hidden=!result.unknown.length;
  $("commit").hidden=false;
});
$("commit").onclick=run(async()=>{
  if (!upload) return;
  await change("import",{...upload,acceptUnknown:$("ack").checked});
  $("uploader").close();
  invalidate();
  notify("已导入本机，未修改扫描名单");
});
$("focusForm").onsubmit=run(async()=>{
  await change("reason",{key:$("focusKey").textContent,text:$("focusText").value});
  $("reasonBox").close();
});
$("manual").onclick=()=>openImport(true);
$("csv").onclick=()=>openImport(false);
$("kind").onchange=format;
$("entry").oninput=$("file").onchange=invalidate;
$("template").onclick=()=>download(csvHeaders[$("kind").value]+"\n",$("kind").value+".csv","text/csv");
$("undo").onclick=run(async()=>{if(confirm("撤销最近一次导入？")) await change("undo");});
$("export").onclick=run(async()=>download(JSON.stringify(await api("export"),null,2),"AutoPush-"+data.today+".json","application/json"));
$("clear").onclick=run(async()=>{
  const confirm=prompt("永久清除本机持仓、导入价格、笔记、反馈和已读标记。输入「删除本机记录」确认。");
  if(confirm) await change("clear",{confirm});
});
document.addEventListener("click",event=>{
  const button=event.target.closest("button");
  if(!button) return;
  const ds=button.dataset;
  if(ds.tab) tab(ds.tab);
  if(ds.close!==undefined) button.closest("dialog").close();
  if(ds.scope) {
    scope=ds.scope;
    document.querySelectorAll("[data-scope]").forEach(b=>b.setAttribute("aria-pressed",String(b===button)));
    limit=35;
    renderFeed();
  }
  if(ds.event) run(()=>detail(ds.event))();
  if(ds.review) run(()=>change("review",{id:ds.review}))();
  if(ds.remove && confirm("移除 "+ds.remove+" 的本机持仓？")) run(()=>change("remove",{key:ds.remove}))();
  if(ds.focus) {
    $("focusKey").textContent=ds.focus;
    $("focusText").value=data.reasons[ds.focus]||"";
    $("reasonBox").showModal();
    $("focusText").focus();
  }
  if(ds.find) {
    [$("market").value,$("query").value]=ds.find.split(":");
    $("days").value="0";
    document.querySelector("[data-scope=all]").click();
    tab("feed");
  }
});
$("refresh").onclick=run(async()=>{await enqueue(load);notify("已重新读取本机档案");});
$("asOf").onchange=run(()=>enqueue(load));
$("resetDate").onclick=run(async()=>{$("asOf").value="";await enqueue(load);});
for(const id of ["market","query","days","sort"]) $(id).oninput=()=>{limit=35;renderFeed();};
$("more").onclick=()=>{limit+=35;renderFeed();};
enqueue(load).catch(err=>$("message").textContent=err.message);
