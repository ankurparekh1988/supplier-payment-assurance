"""Known rows in three tenants, inserted by the administrator before any assertion."""

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection

TENANT_A = UUID("00000000-0000-4000-8000-00000000000a")
TENANT_B = UUID("00000000-0000-4000-8000-00000000000b")
TENANT_C = UUID("00000000-0000-4000-8000-00000000000c")
DIRECTORY_1 = UUID("10000000-0000-4000-8000-000000000001")
DIRECTORY_2 = UUID("10000000-0000-4000-8000-000000000002")
# One subject oid, a member of A and B in directory 1 and of C in directory 2.
SUBJECT = UUID("20000000-0000-4000-8000-000000000001")
AUDITOR = UUID("20000000-0000-4000-8000-000000000002")
ENGAGEMENT_A = UUID("30000000-0000-4000-8000-00000000000a")
OUTBOX_A = UUID("40000000-0000-4000-8000-00000000000a")
OUTBOX_B = UUID("40000000-0000-4000-8000-00000000000b")
AUDIT_A = UUID("50000000-0000-4000-8000-00000000000a")
AUDIT_B = UUID("50000000-0000-4000-8000-00000000000b")
RUN_A = UUID("60000000-0000-4000-8000-00000000000a")
RUN_B = UUID("60000000-0000-4000-8000-00000000000b")
MANIFEST_A = UUID("70000000-0000-4000-8000-00000000000a")
MANIFEST_B = UUID("70000000-0000-4000-8000-00000000000b")

TENANT_TABLES = (
    "engagement",
    "membership_subject",
    "membership",
    "outbox",
    "processed_event",
    "poison_obligation",
    "audit_event",
    "import_run",
    "source_manifest",
    "raw_row",
)

_ROWS = f"""
INSERT INTO spa.tenant (id, status) VALUES
    ('{TENANT_A}', 'ACTIVE'), ('{TENANT_B}', 'ACTIVE'), ('{TENANT_C}', 'SUSPENDED');
INSERT INTO spa.engagement (id, tenant_id, period_start, period_end, record_classes) VALUES
    ('{ENGAGEMENT_A}', '{TENANT_A}', '2026-01-01', '2026-03-31', ARRAY['payment']);
INSERT INTO spa.membership_subject (tenant_id, subject_oid, kind) VALUES
    ('{TENANT_A}', '{SUBJECT}', 'MEMBER'), ('{TENANT_B}', '{SUBJECT}', 'MEMBER'),
    ('{TENANT_C}', '{SUBJECT}', 'MEMBER'), ('{TENANT_A}', '{AUDITOR}', 'AUDITOR');
INSERT INTO spa.membership
    (id, tenant_id, subject_oid, directory_tid, kind, role, engagement_id, revoked_at) VALUES
    (gen_random_uuid(), '{TENANT_A}', '{SUBJECT}', '{DIRECTORY_1}', 'MEMBER',
     'assurance_analyst', NULL, NULL),
    (gen_random_uuid(), '{TENANT_A}', '{SUBJECT}', '{DIRECTORY_1}', 'MEMBER',
     'ap_approver', NULL, now()),
    (gen_random_uuid(), '{TENANT_B}', '{SUBJECT}', '{DIRECTORY_1}', 'MEMBER',
     'ap_clerk', NULL, NULL),
    (gen_random_uuid(), '{TENANT_C}', '{SUBJECT}', '{DIRECTORY_2}', 'MEMBER',
     'admin', NULL, NULL),
    (gen_random_uuid(), '{TENANT_A}', '{AUDITOR}', '{DIRECTORY_1}', 'AUDITOR',
     'auditor', '{ENGAGEMENT_A}', NULL);
INSERT INTO spa.outbox (id, tenant_id, event_type, dedup_key, subject_id, actor_kind,
                        actor_oid, actor_directory_tid, actor_service) VALUES
    ('{OUTBOX_A}', '{TENANT_A}', 'screen_supplier', 'a-1', '{ENGAGEMENT_A}', 'HUMAN',
     '{SUBJECT}', '{DIRECTORY_1}', NULL),
    ('{OUTBOX_B}', '{TENANT_B}', 'refresh_list', 'b-1', NULL, 'SERVICE', NULL, NULL, 'daily');
INSERT INTO spa.processed_event (tenant_id, dedup_key, outbox_id) VALUES
    ('{TENANT_A}', 'a-1', '{OUTBOX_A}');
INSERT INTO spa.poison_obligation (outbox_id, replay_count, tenant_id) VALUES
    ('{OUTBOX_B}', 0, '{TENANT_B}');
INSERT INTO spa.audit_event (id, tenant_id, actor_kind, actor_pseudonym, action, object_type,
                             outcome) VALUES
    ('{AUDIT_A}', '{TENANT_A}', 'HUMAN', 'p:subject', 'membership.read', 'membership',
     'SUCCEEDED'),
    ('{AUDIT_B}', '{TENANT_B}', 'SERVICE', 'service:daily', 'list.refresh', 'list',
     'SUCCEEDED');
INSERT INTO spa.import_run (id, tenant_id, source, period, force_fetch, deadline_at) VALUES
    ('{RUN_A}', '{TENANT_A}', 'leeds-spending', '2026-09-01', true, now() + interval '10 min'),
    ('{RUN_B}', '{TENANT_B}', 'leeds-spending', '2026-09-01', true, now() + interval '10 min');
INSERT INTO spa.source_manifest (id, tenant_id, source, period, version, origin_run_id,
    resource_name, resource_url, effective_url, fetched_at, sha256, byte_size, encoding,
    header_fingerprint, raw_header_fingerprint, adapter_version, licence, licence_evidence_url,
    attribution, publisher_statement, rows_read, rows_staged, raw_delete_by)
SELECT m.id, m.tenant, 'leeds-spending', '2026-09-01', 1, m.run, 'September 2026',
       'https://example.invalid/a.csv', 'https://example.invalid/a.csv', now(),
       repeat('a', 64), 10, 'utf-8',
       repeat('b', 64), repeat('c', 64), 'leeds/1', 'OGL-UK-3.0', 'https://example.invalid',
       'attribution', 'statement', 1, 1, now() + interval '168 hours'
  FROM (VALUES ('{MANIFEST_A}'::uuid, '{TENANT_A}'::uuid, '{RUN_A}'::uuid),
               ('{MANIFEST_B}'::uuid, '{TENANT_B}'::uuid, '{RUN_B}'::uuid)) AS m (id, tenant, run);
INSERT INTO spa.raw_row (tenant_id, manifest_id, record_number, line_number, fields) VALUES
    ('{TENANT_A}', '{MANIFEST_A}', 1, 2, ARRAY['a']),
    ('{TENANT_B}', '{MANIFEST_B}', 1, 2, ARRAY['b']);
UPDATE spa.import_run SET outcome = 'STAGED_NEW_VERSION', finished_at = now(), observation_seq = 1,
    manifest_id = CASE id WHEN '{RUN_A}' THEN '{MANIFEST_A}'::uuid ELSE '{MANIFEST_B}'::uuid END
 WHERE id IN ('{RUN_A}', '{RUN_B}');
"""


async def insert(connection: AsyncConnection) -> None:
    """Insert the rows as the administrator (outside RLS)."""
    for statement in _ROWS.split(";"):
        if statement.strip():
            await connection.exec_driver_sql(statement)
