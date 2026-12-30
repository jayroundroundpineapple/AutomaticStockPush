// Optional browser acceptance. Uses a private, temporary local Git checkout and no remote.
const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const { spawn, execFileSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const tmp = fs.mkdtempSync(path.join(os.tmpdir(),"autopush-browser-"));
const base = path.resolve(__dirname,"..");
const env = {PATH:process.env.PATH,LANG:"en_US.UTF-8",GIT_ALLOW_PROTOCOL:"file",GIT_CONFIG_GLOBAL:os.devNull};
let app, browser;
async function main() {
  execFileSync("git",["init","-qb","main"],{cwd:tmp,env});
  for(const dir of ["src","state","config"]) fs.cpSync(path.join(base,dir),path.join(tmp,dir),{
    recursive:true,filter:p=>fs.statSync(p).isDirectory() || /\.(py|js|css|html|json)$/.test(p) && !/local\.json|fallback\.json/.test(p)
  });
  app = spawn(process.env.PYTHON || "python3.12",["-B","-m","src.admin","--offline","--no-browser","--research-dir",path.join(tmp,"private")],{cwd:tmp,env});
  const url=await new Promise((resolve,reject)=>{
    app.stdout.on("data",b=>{const u=b.toString().match(/http:\/\/127\.0\.0\.1:\d+\/#\S+/);if(u)resolve(u[0]);});
    app.stderr.on("data",b=>reject(Error(b.toString())));
    app.on("exit",()=>reject(Error("server exited")));
  });
  browser = await chromium.launch({executablePath:process.env.CHROME || undefined,headless:true,args:["--disable-background-networking"]});
  const page=await browser.newPage({viewport:{width:1440,height:960}});
  const errors=[];
  page.on("pageerror",e=>errors.push(String(e)));
  page.on("response",r=>{if(r.status()>=400 && !r.url().endsWith('favicon.ico')) errors.push(r.status()+" "+r.url());});
  await page.route("**/*",r=>r.request().url().startsWith(new URL(url).origin+"/")?r.continue():r.abort());
  const endpoint=new URL("/api/research",url).href;
  const untrusted=await page.request.post(endpoint,{data:{market:"us"}});
  assert.equal(untrusted.status(),403);
  const crossOrigin=await page.request.post(endpoint,{data:{market:"us"},headers:{
    Authorization:"Bearer "+new URL(url).hash.slice(1), Origin:"https://example.invalid"}});
  assert.equal(crossOrigin.status(),403);
  await page.goto(url);
  page.setDefaultTimeout(6000);
  const click=s=>page.locator(s).first().click();
  const shot=async name=>{if(process.env.SCREEN_DIR)await page.screenshot({path:path.join(process.env.SCREEN_DIR,name+".png")});};
  await page.waitForSelector("#result:not(:empty)");
  if(!await page.locator(".event").count()) await page.selectOption("#days","0");
  await page.waitForSelector(".event");
  await shot("dashboard");
  const navigation=[];
  for (let i=0;i<10;i++) {
    const started=performance.now();
    await page.locator(".event").first().press("Enter");
    await page.waitForSelector("#article[open]");
    assert.match(await page.locator("#detail").innerText(),/按当前本机规则预览/);
    await click("#detail summary");
    await page.waitForSelector("#detail pre");
    await page.keyboard.press("Escape");
    await click("#check");
    await page.waitForSelector("#healthView dl");
    await click("[data-tab=index]");
    assert.match(await page.locator("#indices").innerText(),/下一次核对/);
    await click("[data-tab=feed]");
    navigation.push(Math.round(performance.now()-started));
  }
  console.log("Automated navigation (ms)",JSON.stringify(navigation));
  await click(".event");
  await page.waitForSelector("#detail .detailTitle");
  await shot("detail");
  // Hold the rating response until a note is submitted in the same dialog.
  let releaseRating, ratingStored;
  const waitForNote = new Promise(resolve=>{ releaseRating=resolve; });
  const waitForRating = new Promise(resolve=>{ ratingStored=resolve; });
  await page.route(endpoint,async route=>{
    if (route.request().postDataJSON()?.action !== "rate") return route.fallback();
    const response = await route.fetch();
    ratingStored();
    await waitForNote;
    await route.fulfill({response});
  });
  await click("[data-rate]");
  await waitForRating;
  await click("#writeNote");
  await page.fill("#reason","核对原始公告");
  await page.fill('[name=counter]',"原始口径已更正");
  await page.fill('[name=due]',"2026-01-01");
  await click("#note button");
  releaseRating();
  await page.waitForSelector("#article",{state:"hidden"});
  await click("[data-tab=notes]");
  assert.match(await page.locator("#journal").textContent(),/核对原始公告/);
  await click("[data-review]");
  await page.getByText("已复查",{exact:true}).waitFor();
  await click("#compare button");
  await page.waitForSelector("#comparison table");
  await click("[data-tab=portfolio]");
  await click("#manual");
  await page.selectOption("#entry select","us");
  await page.fill("#entry [name=symbol]","AAPL");
  await page.fill("#entry [name=quantity]","12");
  await page.fill("#entry [name=cost]","100.25");
  await click("#preview");
  await page.waitForSelector("#sample table");
  if(await page.isVisible("#verify")) await page.check("#ack");
  await click("#commit");
  await page.waitForSelector("#holdings table");
  assert.match(await page.locator("#holdings").textContent(),/1203\.00/);
  await click("[data-focus='us:AAPL']");
  await page.fill("#focusText","跟踪后续披露");
  await click("#focusForm .primary");
  await page.getByText("跟踪后续披露",{exact:true}).waitFor();
  await click("#csv");
  await page.selectOption("#kind","prices");
  await page.setInputFiles("#file",{name:"prices.csv",mimeType:"text/csv",buffer:Buffer.from("market,symbol,date,close,currency,basis\nus,AAPL,2026-12-23,145,USD,raw\n")});
  await click("#preview");
  await page.waitForSelector("#sample table");
  if(await page.isVisible("#verify"))await page.check("#ack");
  await click("#commit");
  await page.waitForSelector("#uploader",{state:"hidden"});
  page.once("dialog",d=>d.accept());
  await click("#undo");
  await page.getByText(/本机保存了 0 条/).waitFor();
  await page.setViewportSize({width:375,height:840});
  for (const tab of ["portfolio","index","notes","health","feed"]) {
    await click("[data-tab="+tab+"]");
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth),375,tab+" overflows");
  }
  await page.waitForSelector("#toast",{state:"hidden"});
  await shot("phone");
  await page.fill("#asOf","2026-12-10");
  await page.waitForSelector("#resetDate");
  await click("#resetDate");
  await page.waitForSelector("#resetDate",{state:"hidden"});
  await click('a[href="/watchlist"]');
  await page.waitForSelector("#rows tr");
  await page.fill("#start","23:00");await page.fill("#end","06:00");await click("#preferences");
  await page.getByText("已保存本机草稿。").waitFor();
  assert(await page.locator("#publish").isDisabled());
  await click('a[href="/"]');
  await page.waitForSelector("#holdings table",{state:"attached"});
  assert.deepEqual(errors,[]);
  console.log("Workbench passed: 5 tabs, detail, feedback, notes, replay, CSV, undo, portfolio, draft, 375px, authentication");
}
main().catch(e=>{console.error(e);process.exitCode=1;}).finally(async()=>{
  if(browser) await browser.close();
  if(app) app.kill();
  fs.rmSync(tmp,{recursive:true,force:true});
});
