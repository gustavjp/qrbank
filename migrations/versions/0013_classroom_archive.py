"""Synchronize archive actions with writes to classroom-owned records."""

from alembic import op


revision = "0013_classroom_archive"
down_revision = "0012_auth_request_buckets"
branch_labels = None
depends_on = None

# Membership remains independently revocable after archiving. Students are
# standalone records; their classroom enrollment and ledger stay frozen.
CLASSROOM_TABLES = (
    "actions", "admin_audit_events", "automation_runs", "behavior_events",
    "behavior_reasons", "classroom_settings", "enrollments", "financial_requests",
    "financial_transactions", "job_assignments", "jobs", "quick_actions",
    "reward_inventory_events", "reward_purchases", "rewards", "scheduled_payments",
)
TRIGGER = "qrbank_guard_classroom_archive"


def upgrade() -> None:
    op.execute("""
        CREATE FUNCTION qrbank_require_active_classroom(target uuid)
        RETURNS void LANGUAGE plpgsql AS $$
        DECLARE archived timestamptz;
        BEGIN
            IF target IS NULL THEN RETURN; END IF;
            -- Hold the lock through commit so a concurrent archive has a
            -- well-defined cutoff for every classroom-owned write.
            SELECT archived_at INTO archived FROM classrooms
             WHERE id = target FOR SHARE;
            IF archived IS NOT NULL THEN
                RAISE EXCEPTION 'Archived classrooms are read-only'
                    USING ERRCODE = '23514', CONSTRAINT = 'classroom_archived';
            END IF;
        END;
        $$;
    """)
    op.execute("""
        CREATE FUNCTION qrbank_guard_classroom_write()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                PERFORM qrbank_require_active_classroom(OLD.classroom_id);
            END IF;
            IF TG_OP = 'INSERT' THEN
                PERFORM qrbank_require_active_classroom(NEW.classroom_id);
            ELSIF TG_OP = 'UPDATE' AND NEW.classroom_id IS DISTINCT FROM OLD.classroom_id THEN
                PERFORM qrbank_require_active_classroom(NEW.classroom_id);
            END IF;
            IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
            RETURN NEW;
        END;
        $$;
    """)
    op.execute("""
        CREATE FUNCTION qrbank_guard_fulfillment_write()
        RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP <> 'INSERT' THEN
                PERFORM qrbank_require_active_classroom(classroom_id)
                  FROM reward_purchases WHERE id = OLD.reward_purchase_id;
            END IF;
            IF TG_OP = 'INSERT' THEN
                PERFORM qrbank_require_active_classroom(classroom_id)
                  FROM reward_purchases WHERE id = NEW.reward_purchase_id;
            ELSIF TG_OP = 'UPDATE' AND NEW.reward_purchase_id IS DISTINCT FROM OLD.reward_purchase_id THEN
                PERFORM qrbank_require_active_classroom(classroom_id)
                  FROM reward_purchases WHERE id = NEW.reward_purchase_id;
            END IF;
            IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
            RETURN NEW;
        END;
        $$;
    """)
    for table in CLASSROOM_TABLES:
        op.execute(
            f"CREATE TRIGGER {TRIGGER} BEFORE INSERT OR UPDATE OR DELETE ON {table} "
            "FOR EACH ROW EXECUTE FUNCTION qrbank_guard_classroom_write()"
        )
    op.execute(
        f"CREATE TRIGGER {TRIGGER} BEFORE INSERT OR UPDATE OR DELETE ON reward_fulfillment_events "
        "FOR EACH ROW EXECUTE FUNCTION qrbank_guard_fulfillment_write()"
    )


def downgrade() -> None:
    for table in (*CLASSROOM_TABLES, "reward_fulfillment_events"):
        op.execute(f"DROP TRIGGER {TRIGGER} ON {table}")
    op.execute("DROP FUNCTION qrbank_guard_fulfillment_write()")
    op.execute("DROP FUNCTION qrbank_guard_classroom_write()")
    op.execute("DROP FUNCTION qrbank_require_active_classroom(uuid)")
