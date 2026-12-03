"""Store shared, short-lived authentication rate-limit counters."""

from alembic import op
import sqlalchemy as sa


revision = "0012_auth_request_buckets"
down_revision = "0011_manual_financial_category"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "auth_request_buckets",
        sa.Column("bucket_key", sa.LargeBinary(32), primary_key=True),
        sa.Column("window_start", sa.BigInteger(), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.CheckConstraint("attempts > 0", name="ck_auth_request_buckets__positive_attempts"),
    )
    op.create_index("ix_auth_request_buckets__window_start", "auth_request_buckets", ["window_start"])


def downgrade() -> None:
    op.drop_table("auth_request_buckets")
