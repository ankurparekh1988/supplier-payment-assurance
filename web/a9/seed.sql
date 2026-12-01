-- Local A9 test data, run by the local database administrator. Safe to rerun.
-- Variables (passed with psql -v): oid = your Entra Object ID, tid = your Directory
-- (tenant) ID. Touches only the dedicated test tenant ...a9a9; nothing else.
\set ON_ERROR_STOP on
\set tenant '00000000-0000-4000-8000-00000000a9a9'
BEGIN;
INSERT INTO spa.tenant (id, status) VALUES (:'tenant', 'ACTIVE') ON CONFLICT DO NOTHING;
INSERT INTO spa.membership_subject (tenant_id, subject_oid, kind)
  VALUES (:'tenant', :'oid', 'MEMBER') ON CONFLICT DO NOTHING;
-- A membership from an earlier run with a different directory or person is retired.
UPDATE spa.membership SET revoked_at = now()
 WHERE tenant_id = :'tenant' AND revoked_at IS NULL
   AND (subject_oid <> :'oid' OR directory_tid <> :'tid');
INSERT INTO spa.membership (id, tenant_id, subject_oid, directory_tid, kind, role)
SELECT gen_random_uuid(), :'tenant', :'oid', :'tid', 'MEMBER', 'admin'
 WHERE NOT EXISTS (
   SELECT 1 FROM spa.membership
    WHERE tenant_id = :'tenant' AND subject_oid = :'oid' AND directory_tid = :'tid'
      AND role = 'admin' AND revoked_at IS NULL);
-- Each run starts without a session or challenge, so its results are its own.
DELETE FROM spa.step_up_challenge WHERE tenant_id = :'tenant';
DELETE FROM spa.user_session WHERE tenant_id = :'tenant';
COMMIT;
SELECT 'A9 test data ready' AS result;
