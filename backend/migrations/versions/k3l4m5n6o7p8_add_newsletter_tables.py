"""Add daily_reports, newsletter_items, and processed_threads tables

Creates the PostgreSQL schema for the automated daily newsletter pipeline,
linking each digested newsletter bullet item to its iCognition ``document`` row
and storing newsletter source labels for tagging/filtering.

Revision ID: k3l4m5n6o7p8
Revises: j2k3l4m5n6o7
Create Date: 2026-12-23
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "k3l4m5n6o7p8"
down_revision: Union[str, Sequence[str], None] = "j2k3l4m5n6o7"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "daily_reports",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("report_date", sa.Date(), nullable=False),
        sa.Column("headline_summary", sa.Text(), nullable=False),
        sa.Column("threads_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("raw_json", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("report_date", name="uq_daily_reports_report_date"),
    )

    op.create_table(
        "newsletter_items",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("report_id", sa.BigInteger(), nullable=False),
        sa.Column("document_id", sa.Integer(), nullable=True),
        sa.Column("category", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False),
        sa.Column("sources", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("newsletter_sources", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column("thread_ids", postgresql.ARRAY(sa.Text()), server_default="{}", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.CheckConstraint(
            "category IN ('Tech', 'Business', 'Politics')",
            name="ck_newsletter_items_category",
        ),
        sa.ForeignKeyConstraint(["report_id"], ["daily_reports.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["document_id"], ["document.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("idx_newsletter_items_report_id", "newsletter_items", ["report_id"])
    op.create_index("idx_newsletter_items_category", "newsletter_items", ["category"])
    op.create_index("idx_newsletter_items_document_id", "newsletter_items", ["document_id"])

    op.create_table(
        "processed_threads",
        sa.Column("thread_id", sa.Text(), nullable=False),
        sa.Column("report_id", sa.BigInteger(), nullable=True),
        sa.Column("sender", sa.Text(), nullable=True),
        sa.Column("newsletter_source", sa.Text(), nullable=True),
        sa.Column("subject", sa.Text(), nullable=True),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("gmail_updated", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("processed_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["report_id"], ["daily_reports.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("thread_id"),
    )


def downgrade() -> None:
    op.drop_table("processed_threads")
    op.drop_index("idx_newsletter_items_document_id", table_name="newsletter_items")
    op.drop_index("idx_newsletter_items_category", table_name="newsletter_items")
    op.drop_index("idx_newsletter_items_report_id", table_name="newsletter_items")
    op.drop_table("newsletter_items")
    op.drop_table("daily_reports")
