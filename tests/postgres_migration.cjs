// Optional isolated PostgreSQL acceptance. No server, network, role secrets or persistent DB.
const {PGlite}=require("@electric-sql/pglite");
const fs=require("node:fs");
const path=require("node:path");
const {execFileSync}=require("node:child_process");
const assert=require("node:assert/strict");
const root=path.resolve(__dirname,"..");
const schema=fs.readFileSync(path.join(root,"src/saas/schema.sql"),"utf8");
const old=execFileSync("git",["show","33eca36:src/saas/schema.sql"],{cwd:root,encoding:"utf8"});
async function verify() {
  const db=new PGlite();
  const scalar=async(sql,params=[])=>Object.values((await db.query(sql,params)).rows[0])[0];
  try {
    const now="2026-12-20T00:00:00+00:00";
    await db.exec("CREATE ROLE service_role BYPASSRLS; CREATE ROLE anon; CREATE ROLE authenticated;");
    await db.exec(old);
    await db.query("insert into redeem_codes(code,plan,days,created_at) values('one','pro_19_9',30,$1),('two','basic_9_9',90,$1)",[now]);
    await db.exec(schema);
    await db.exec(schema);
    await db.exec("SET ROLE service_role");
    const redeem=(code,sub="")=>scalar("select autopush_redeem($1,$2,'fixture','','2026-12-20T00:00:00+00:00')",[code,sub]);
    assert.ok((await redeem("one","absent")).error);
    const first=(await redeem("one")).subscriber;
    assert.equal(first.plan,"pro_19_9");
    assert.ok((await redeem("one")).error);
    const saved=await scalar("select autopush_watchlist($1,$2,$3,$4)",[first.id,first.plan,JSON.stringify([{market:"cn",symbol:"000001",name:"demo",urgent:1,spotlight:0,verified:1}]),now]);
    assert.equal(saved.subscriber.id,first.id);
    const renewal=await redeem("two","fixture");
    assert.equal(renewal.subscriber.id,first.id);
    assert.equal(Date.parse(renewal.subscriber.expires_at)-Date.parse(first.expires_at),90*86400000);
    assert.equal(renewal.subscriber.plan,first.plan);
    const page=await scalar("select autopush_page('users','fixture','all',1,50)");
    assert.equal(page.rows[0].watchlist_count,1);
    assert.equal(page.rows[0].channel_target_enc,undefined);
    assert.equal((await scalar("select autopush_page('codes','','used',2,1)")).page,2);
    assert.equal((await scalar("select autopush_stats($1)",[now])).active_pro_19_9,1);
    const input=JSON.stringify([{bucket:"users",key:"fixture",value:"note"}]);
    assert.equal((await scalar("select autopush_import_fallback($1)",[input])).applied,1);
    assert.equal((await scalar("select autopush_import_fallback($1)",[input])).already_checked,1);
    await db.exec("RESET ROLE; SET ROLE anon");
    await assert.rejects(()=>scalar("select autopush_page('users','','all',1,50)"), /permission denied/);
    await assert.rejects(()=>scalar("select count(*) from users"), /permission denied/);
    console.log("PostgreSQL (PGlite) passed: old schema, repeat migration, 5 RPCs, access separation");
  } finally { await db.close(); }
}
verify().catch(e=>{console.error(e.message,e.detail,e.where,e.position);process.exitCode=1;});
