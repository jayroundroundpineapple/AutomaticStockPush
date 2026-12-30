// Standalone offline acceptance using ephemeral PostgreSQL. Run with the same PGlite as postgres_migration.cjs.
const { PGlite } = require("@electric-sql/pglite");
const fs = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");

const dir = path.resolve(__dirname, "../src/saas");
const schema = fs.readFileSync(path.join(dir, "schema.sql"), "utf8");
const cutover = fs.readFileSync(path.join(dir, "cloud_cutover.sql"), "utf8");
const rollback = cutover.match(/\/\* ROLLBACK SQL\n([\s\S]*?)\n\*\//)[1];

async function verify() {
    const db = new PGlite();
    const query = (sql, args) => db.query(sql, args);
    const exec = (sql) => db.exec(sql);
    const scalar = async (sql) => Object.values((await query(sql)).rows[0])[0];
    const marker = "SELECT version,document::jsonb AS document FROM dispatch_checkpoints WHERE scope='deployment' AND slot='cloud-v1'";
    const inserts = "INSERT INTO delivery_logs(user_id,batch_id,market,part_hash,status,created_at,updated_at) VALUES(1,$1,'us','part',$2,'now','now')";
    const insert = (batch, status) => query(inserts, [batch, status]);
    const rejected = (action, code) => assert.rejects(action, (err) => err.code === code);
    async function rejectsTransaction(script, code) {
        await rejected(() => exec(script), code);
        await exec("ROLLBACK");
    }

    try {
        await exec("CREATE ROLE service_role BYPASSRLS; CREATE ROLE anon; CREATE ROLE authenticated;");
        await exec(schema);
        await exec("INSERT INTO users(sub_code,plan,expires_at,created_at,updated_at) VALUES('fixture','pro_19_9','2099-01-01','now','now')");
        await insert("inflight", "sending");
        await insert("retry", "retry");
        await insert("failed", "failed");

        // An in-flight delivery prevents installation of either the marker or the claim fence.
        await rejectsTransaction(cutover, "55000");
        assert.equal((await query(marker)).rows.length, 0);
        assert.equal(await scalar("SELECT to_regprocedure('public.autopush_fence_legacy_delivery()') IS NULL"), true);
        await insert("still-legacy", "accepted");
        await exec("UPDATE delivery_logs SET status='accepted' WHERE batch_id='inflight'");

        // A later migration error also rolls back installed triggers and the switch.
        await rejectsTransaction(cutover.replace("\nCOMMIT;", "\nSELECT 1/0;\nCOMMIT;"), "22012");
        assert.equal((await query(marker)).rows.length, 0);
        await insert("still-legacy-2", "accepted");
        await exec(cutover);
        await exec(cutover);
        assert.deepEqual((await query(marker)).rows, [{version:1, document:{enabled:true}}]);
        assert.equal(await scalar("SELECT count(*)::int FROM delivery_logs"), 5);

        // Simulate recovery of an old sending row from backup (owner-only maintenance).
        await exec(`BEGIN;
            ALTER TABLE delivery_logs DISABLE TRIGGER autopush_block_legacy_reclaim;
            UPDATE delivery_logs SET status='sending' WHERE batch_id='inflight';
            ALTER TABLE delivery_logs ENABLE TRIGGER autopush_block_legacy_reclaim;
            COMMIT;`);
        await exec("GRANT TRUNCATE ON dispatch_checkpoints TO service_role; SET ROLE service_role");
        await rejected(() => insert("new", "sending"), "55000");
        await rejected(() => insert("manual", "accepted"), "55000");
        await rejected(() => query(inserts + " ON CONFLICT DO NOTHING", ["inflight","sending"]), "55000");
        for (const batch of ["inflight","failed","retry","a-zero-row-patch"]) {
            await rejected(() => query("UPDATE delivery_logs SET status='sending' WHERE batch_id=$1", [batch]), "55000");
        }
        // Failure anywhere in a multi-row UPDATE undoes all its tentative row changes.
        await rejected(() => query("UPDATE delivery_logs SET status=CASE WHEN batch_id='retry' THEN 'sending' ELSE 'accepted' END"), "55000");
        assert.equal(await scalar("SELECT status FROM delivery_logs WHERE batch_id='failed'"), "failed");
        await exec("UPDATE delivery_logs SET status='accepted',code='200' WHERE batch_id='inflight'");
        assert.equal(await scalar("SELECT status FROM delivery_logs WHERE batch_id='inflight'"), "accepted");

        // Ordinary v2 checkpoint, manifest and heartbeat writes remain available to service_role.
        await exec(`INSERT INTO dispatch_checkpoints VALUES('completed','x',1,'{}');
            UPDATE dispatch_checkpoints SET version=2 WHERE scope='completed';
            INSERT INTO dispatch_manifests VALUES(1,'us','cloud','daily',1,1,'fixture','now','now');
            INSERT INTO heartbeats VALUES('cloud','us','fixture','ok','now');`);
        assert.equal((await query(marker)).rows[0].document.enabled, true);
        await rejected(() => exec("UPDATE dispatch_checkpoints SET document='{}' WHERE scope='deployment'"), "42501");
        await rejected(() => exec("DELETE FROM dispatch_checkpoints WHERE scope='deployment'"), "42501");
        await rejected(() => exec("UPDATE dispatch_checkpoints SET slot='other' WHERE scope='deployment'"), "42501");
        await rejected(() => exec("UPDATE dispatch_checkpoints SET scope='deployment',slot='cloud-v1' WHERE scope='completed'"), "42501");
        await rejected(() => exec("TRUNCATE dispatch_checkpoints"), "42501");
        await rejected(() => exec("ALTER TABLE delivery_logs DISABLE TRIGGER autopush_block_legacy_insert"), "42501");
        await exec("RESET ROLE; SET ROLE anon");
        await rejected(() => query(marker), "42501");
        await exec("RESET ROLE; SET ROLE authenticated");
        await rejected(() => insert("unauthorized", "sending"), "42501");
        await exec("RESET ROLE");

        // The documented rollback refuses unresolved v2 work and preserves the entire fence.
        await rejectsTransaction(rollback, "55000");
        assert.equal((await query(marker)).rows[0].document.enabled, true);
        await rejected(() => insert("still-blocked", "sending"), "55000");
        await exec("UPDATE dispatch_manifests SET unfinished=0 WHERE batch_id='cloud'");
        await exec(rollback);
        await exec(rollback);
        await exec("SET ROLE service_role");
        assert.equal((await query(marker)).rows.length, 0);
        assert.equal(await scalar("SELECT count(*)::int FROM dispatch_manifests"), 1);
        assert.equal(await scalar("SELECT version FROM dispatch_checkpoints WHERE scope='completed'"), 2);
        await insert("after-rollback", "sending");
        assert.equal(await scalar("SELECT count(*)::int FROM delivery_logs"), 6);
        console.log("PostgreSQL cutover passed: atomicity, in-flight refusal, claims, receipts, roles, repeat execution and rollback.");
    } finally {
        await db.close();
    }
}

verify().catch((err) => { console.error(err); process.exitCode = 1; });
