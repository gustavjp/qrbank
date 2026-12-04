"""Keep scanner sound selections independently of uploaded audio."""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision = "0015_scanner_sound_presets"
down_revision = "0014_classroom_scan_sounds"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "classroom_scan_sound_presets",
        sa.Column("classroom_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("cue", sa.Text(), nullable=False),
        sa.Column("preset", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint("classroom_id", "cue"),
        sa.ForeignKeyConstraint(["classroom_id"], ["classrooms.id"]),
        sa.CheckConstraint("cue IN ('student', 'add', 'deduct', 'error')", name="scan_preset_cue"),
        sa.CheckConstraint("preset IN ('classic', 'soft', 'bright')", name="scan_preset_name"),
    )
    op.execute(
        "CREATE TRIGGER qrbank_guard_classroom_archive BEFORE INSERT OR UPDATE OR DELETE "
        "ON classroom_scan_sound_presets FOR EACH ROW EXECUTE FUNCTION qrbank_guard_classroom_write()"
    )


def downgrade() -> None:
    op.drop_table("classroom_scan_sound_presets")
