"""The case-line guard probes by key per inserted line.

Revision ID: 0010
Revises: 0009

``spa.guard_case_payment`` checked a statement's new ``case_payment`` rows with one join
over the payments, the build's targets, the runs and the reversals. When the planner
hashed that join it read the tenant's payments wholesale, and a hosted build of a few
dozen lines ran past the 2 s statement limit. The same checks now run per inserted line,
each a lookup by the full key of its table, so what the guard reads follows the rows
written, not the plan. The rules and the refusal are unchanged.
"""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

_HEADER = """CREATE OR REPLACE FUNCTION spa.guard_case_payment() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        {declare}
        BEGIN
{body}
        END
    $$"""

# Each line is its payment, at its amount, cited from its own pinned run. A line whose
# revision or payment is missing is the foreign keys' to refuse, as before.
_KEYED = """            FOR a IN SELECT * FROM added LOOP
                SELECT v.build_id INTO v_build FROM spa.case_revision v
                 WHERE v.tenant_id = a.tenant_id AND v.case_id = a.case_id
                   AND v.revision_no = a.revision_no;
                CONTINUE WHEN NOT FOUND;
                SELECT p.amount, p.source, p.period, p.manifest_id
                  INTO p_amount, p_source, p_period, p_manifest
                  FROM spa.payment p WHERE p.tenant_id = a.tenant_id AND p.id = a.payment_id;
                CONTINUE WHEN NOT FOUND;
                SELECT t.source, t.run_id INTO t_source, t_run
                  FROM spa.case_build_target t
                 WHERE t.tenant_id = a.tenant_id AND t.build_id = v_build
                   AND t.source = p_source AND t.period = p_period;
                SELECT r.manifest_id INTO r_manifest FROM spa.duplicate_run r
                 WHERE r.tenant_id = a.tenant_id AND r.id = a.target_run_id;
                SELECT x.status, x.payment_id INTO x_status, x_payment
                  FROM spa.duplicate_reversal x
                 WHERE x.tenant_id = a.tenant_id AND x.run_id = a.target_run_id
                   AND x.payment_id = a.payment_id;
                IF a.gross <> p_amount
                   OR t_source IS NULL
                   OR t_run IS DISTINCT FROM a.target_run_id
                   OR (a.target_run_id IS NOT NULL AND r_manifest <> p_manifest)
                   OR (a.reversal_source = 'ROW'
                       AND x_status IS DISTINCT FROM a.reversal_status)
                   OR (a.reversal_source = 'DERIVED' AND x_payment IS NOT NULL) THEN
                    RAISE EXCEPTION 'case_payment doesn''t match its pinned evidence';
                END IF;
            END LOOP;
            RETURN NULL;"""
_KEYED_DECLARE = """DECLARE
            a record;
            v_build spa.case_revision.build_id%TYPE;
            p_amount spa.payment.amount%TYPE;
            p_source spa.payment.source%TYPE;
            p_period spa.payment.period%TYPE;
            p_manifest spa.payment.manifest_id%TYPE;
            t_source spa.case_build_target.source%TYPE;
            t_run spa.case_build_target.run_id%TYPE;
            r_manifest spa.duplicate_run.manifest_id%TYPE;
            x_status spa.duplicate_reversal.status%TYPE;
            x_payment spa.duplicate_reversal.payment_id%TYPE;"""

# 0008's set-based body, restored by the downgrade.
_JOINED = """            IF EXISTS (
                SELECT 1 FROM added a
                  JOIN spa.case_revision v ON v.tenant_id = a.tenant_id
                   AND v.case_id = a.case_id AND v.revision_no = a.revision_no
                  JOIN spa.payment p ON p.tenant_id = a.tenant_id AND p.id = a.payment_id
                  LEFT JOIN spa.case_build_target t ON t.tenant_id = a.tenant_id
                   AND t.build_id = v.build_id AND t.source = p.source AND t.period = p.period
                  LEFT JOIN spa.duplicate_run r ON r.tenant_id = a.tenant_id
                   AND r.id = a.target_run_id
                  LEFT JOIN spa.duplicate_reversal x ON x.tenant_id = a.tenant_id
                   AND x.run_id = a.target_run_id AND x.payment_id = a.payment_id
                 WHERE a.gross <> p.amount
                    OR t.source IS NULL
                    OR t.run_id IS DISTINCT FROM a.target_run_id
                    OR (a.target_run_id IS NOT NULL AND r.manifest_id <> p.manifest_id)
                    OR (a.reversal_source = 'ROW' AND x.status IS DISTINCT FROM a.reversal_status)
                    OR (a.reversal_source = 'DERIVED' AND x.payment_id IS NOT NULL)) THEN
                RAISE EXCEPTION 'case_payment doesn''t match its pinned evidence';
            END IF;
            RETURN NULL;"""


def upgrade() -> None:
    """Replace the case-line guard's join with per-line key lookups."""
    op.get_bind().exec_driver_sql(_HEADER.format(declare=_KEYED_DECLARE, body=_KEYED))


def downgrade() -> None:
    """Restore 0008's set-based guard."""
    op.get_bind().exec_driver_sql(_HEADER.format(declare="", body=_JOINED))
