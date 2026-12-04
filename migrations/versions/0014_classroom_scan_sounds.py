"""Store optional classroom-scoped scanner sounds."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "0014_classroom_scan_sounds"
down_revision = "0013_classroom_archive"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "classroom_scan_sounds",
        sa.Column("classroom_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("cue", sa.Text(), nullable=False),
        sa.Column("wav_bytes", sa.LargeBinary(), nullable=False),
        sa.PrimaryKeyConstraint("classroom_id", "cue"),
        sa.ForeignKeyConstraint(["classroom_id"], ["classrooms.id"]),
        sa.CheckConstraint("cue IN ('student', 'add', 'deduct', 'error')", name="scan_sound_cue"),
        sa.CheckConstraint("octet_length(wav_bytes) BETWEEN 45 AND 262144", name="scan_sound_size"),
    )
    op.execute(
        "CREATE TRIGGER qrbank_guard_classroom_archive BEFORE INSERT OR UPDATE OR DELETE "
        "ON classroom_scan_sounds FOR EACH ROW EXECUTE FUNCTION qrbank_guard_classroom_write()"
    )


def downgrade() -> None:
    op.drop_table("classroom_scan_sounds")
