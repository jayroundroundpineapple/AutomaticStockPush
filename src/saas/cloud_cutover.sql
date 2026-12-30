-- Run as the AutoPush table owner, after schema.sql, on the intended Supabase project.
-- Stop new cloud senders before cutover. An already-issued provider request, a manual
-- test/welcome/operations push and a personal SQLite sender do not share this DB fence.
BEGIN ISOLATION LEVEL READ COMMITTED;
SET LOCAL lock_timeout = '5s';
SET LOCAL search_path = pg_catalog, public, pg_temp;
LOCK TABLE public.delivery_logs, public.dispatch_checkpoints IN SHARE ROW EXCLUSIVE MODE;

DO $check$
BEGIN
    IF EXISTS (SELECT 1 FROM public.delivery_logs WHERE status = 'sending') THEN
        RAISE EXCEPTION USING ERRCODE = '55000',
            MESSAGE = 'Cutover refused: legacy deliveries are still sending',
            HINT = 'Reconcile provider receipts and drain the legacy sender before retrying.';
    END IF;
END
$check$;

CREATE OR REPLACE FUNCTION public.autopush_fence_legacy_delivery()
RETURNS trigger LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $guard$
BEGIN
    IF TG_OP = 'INSERT' THEN
        RAISE EXCEPTION USING ERRCODE = '55000', MESSAGE = 'Legacy delivery claims are disabled';
    END IF;
    -- An old worker may have attempted INSERT before cutover and still issue its
    -- reclaim PATCH afterwards. Even a zero-row UPDATE must error: --force can
    -- otherwise send on a false claim. Existing matching final receipts can settle.
    IF NOT EXISTS (SELECT 1 FROM changed_legacy_deliveries)
       OR EXISTS (SELECT 1 FROM changed_legacy_deliveries WHERE status = 'sending') THEN
        RAISE EXCEPTION USING ERRCODE = '55000', MESSAGE = 'Legacy delivery claims are disabled';
    END IF;
    RETURN NULL;
END
$guard$;
REVOKE ALL ON FUNCTION public.autopush_fence_legacy_delivery() FROM PUBLIC, anon, authenticated, service_role;
DROP TRIGGER IF EXISTS autopush_block_legacy_insert ON public.delivery_logs;
CREATE TRIGGER autopush_block_legacy_insert BEFORE INSERT ON public.delivery_logs
    FOR EACH STATEMENT EXECUTE FUNCTION public.autopush_fence_legacy_delivery();
DROP TRIGGER IF EXISTS autopush_block_legacy_reclaim ON public.delivery_logs;
CREATE TRIGGER autopush_block_legacy_reclaim AFTER UPDATE ON public.delivery_logs
    REFERENCING NEW TABLE AS changed_legacy_deliveries
    FOR EACH STATEMENT EXECUTE FUNCTION public.autopush_fence_legacy_delivery();

-- Only the migration owner may change the reserved switch, by dropping its named
-- triggers inside this locked transaction. Normal application checkpoints keep their API.
CREATE OR REPLACE FUNCTION public.autopush_protect_cloud_switch()
RETURNS trigger LANGUAGE plpgsql SECURITY INVOKER SET search_path = pg_catalog, pg_temp AS $switch$
BEGIN
    IF TG_OP = 'TRUNCATE' THEN
        RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'Deployment switch is migration-managed';
    END IF;
    IF TG_OP IN ('UPDATE','DELETE') THEN
        IF OLD.scope = 'deployment' AND OLD.slot = 'cloud-v1' THEN
            RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'Deployment switch is migration-managed';
        END IF;
    END IF;
    IF TG_OP IN ('INSERT','UPDATE') THEN
        IF NEW.scope = 'deployment' AND NEW.slot = 'cloud-v1' THEN
            RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'Deployment switch is migration-managed';
        END IF;
        RETURN NEW;
    END IF;
    RETURN OLD;
END
$switch$;
REVOKE ALL ON FUNCTION public.autopush_protect_cloud_switch() FROM PUBLIC, anon, authenticated, service_role;
DROP TRIGGER IF EXISTS autopush_cloud_switch_row ON public.dispatch_checkpoints;
DROP TRIGGER IF EXISTS autopush_cloud_switch_truncate ON public.dispatch_checkpoints;

INSERT INTO public.dispatch_checkpoints AS current_switch (scope, slot, version, document)
VALUES ('deployment','cloud-v1',1,'{"enabled":true}')
ON CONFLICT (scope,slot) DO UPDATE
    SET version = current_switch.version + 1, document = EXCLUDED.document
    WHERE current_switch.document::jsonb IS DISTINCT FROM EXCLUDED.document::jsonb;

CREATE TRIGGER autopush_cloud_switch_row BEFORE INSERT OR UPDATE OR DELETE ON public.dispatch_checkpoints
    FOR EACH ROW EXECUTE FUNCTION public.autopush_protect_cloud_switch();
CREATE TRIGGER autopush_cloud_switch_truncate BEFORE TRUNCATE ON public.dispatch_checkpoints
    FOR EACH STATEMENT EXECUTE FUNCTION public.autopush_protect_cloud_switch();
COMMIT;

-- Rollback requires stopping/draining all cloud writers first. Inactive or stale heartbeats
-- do not establish this. Confirm old senders cannot replay batches accepted by v2 before
-- enabling them. Preserve both ledgers; never clear a sending/unknown row just to roll back.
-- The following separate transaction is intentionally not executed by the forward script.
/* ROLLBACK SQL
BEGIN ISOLATION LEVEL READ COMMITTED;
SET LOCAL lock_timeout = '5s';
SET LOCAL search_path = pg_catalog, public, pg_temp;
LOCK TABLE public.delivery_logs, public.dispatch_checkpoints, public.dispatch_manifests IN SHARE ROW EXCLUSIVE MODE;
DO $check$
BEGIN
    IF EXISTS (SELECT 1 FROM public.dispatch_manifests WHERE unfinished <> 0) THEN
        RAISE EXCEPTION USING ERRCODE = '55000', MESSAGE = 'Rollback refused: unfinished cloud manifests';
    END IF;
END
$check$;
DROP TRIGGER IF EXISTS autopush_cloud_switch_row ON public.dispatch_checkpoints;
DROP TRIGGER IF EXISTS autopush_cloud_switch_truncate ON public.dispatch_checkpoints;
DELETE FROM public.dispatch_checkpoints WHERE scope = 'deployment' AND slot = 'cloud-v1';
DROP TRIGGER IF EXISTS autopush_block_legacy_insert ON public.delivery_logs;
DROP TRIGGER IF EXISTS autopush_block_legacy_reclaim ON public.delivery_logs;
DROP FUNCTION IF EXISTS public.autopush_protect_cloud_switch();
DROP FUNCTION IF EXISTS public.autopush_fence_legacy_delivery();
COMMIT;
*/
