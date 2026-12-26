"""
SQLModel database tables for the Daily Newsletter Pipeline.

Tables:
- ``daily_reports``      — one row per report date (YYYY-MM-DD in REPORT_TIMEZONE)
- ``newsletter_items``   — individual digested stories, each linked to an iCognition ``document``
- ``processed_threads``  — Gmail thread_id ledger ensuring idempotency and post-commit Gmail mutation tracking
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, List, Optional

from sqlalchemy import BigInteger, Boolean, CheckConstraint, Column, Date, DateTime, ForeignKey, Index, Integer, Text, func
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlmodel import Field, SQLModel


class DailyReport(SQLModel, table=True):
    __tablename__ = "daily_reports"

    id: Optional[int] = Field(
        default=None,
        sa_column=Column(BigInteger, primary_key=True, autoincrement=True),
    )
    report_date: date = Field(sa_column=Column(Date, nullable=False, unique=True))
    headline_summary: str = Field(sa_column=Column(Text, nullable=False))
    threads_count: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    raw_json: Dict[str, Any] = Field(default_factory=dict, sa_column=Column(JSONB, nullable=False))
    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()),
    )
    updated_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()),
    )


class NewsletterItem(SQLModel, table=True):
    __tablename__ = "newsletter_items"
    __table_args__ = (
        CheckConstraint(
            "category IN ('Tech', 'Business', 'Politics')",
            name="ck_newsletter_items_category",
        ),
        Index("idx_newsletter_items_report_id", "report_id"),
        Index("idx_newsletter_items_category", "category"),
        Index("idx_newsletter_items_document_id", "document_id"),
    )

    id: Optional[int] = Field(
        default=None,
        sa_column=Column(BigInteger, primary_key=True, autoincrement=True),
    )
    report_id: int = Field(
        sa_column=Column(BigInteger, ForeignKey("daily_reports.id", ondelete="CASCADE"), nullable=False)
    )
    document_id: Optional[int] = Field(
        default=None,
        sa_column=Column(Integer, ForeignKey("document.id", ondelete="SET NULL"), nullable=True),
    )
    category: str = Field(sa_column=Column(Text, nullable=False))
    title: str = Field(sa_column=Column(Text, nullable=False))
    summary: str = Field(sa_column=Column(Text, nullable=False))
    sources: List[Dict[str, str]] = Field(default_factory=list, sa_column=Column(JSONB, nullable=False))
    newsletter_sources: List[str] = Field(
        default_factory=list,
        sa_column=Column(ARRAY(Text), nullable=False, server_default="{}"),
    )
    thread_ids: List[str] = Field(
        default_factory=list,
        sa_column=Column(ARRAY(Text), nullable=False, server_default="{}"),
    )
    created_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()),
    )


class ProcessedThread(SQLModel, table=True):
    __tablename__ = "processed_threads"

    thread_id: str = Field(sa_column=Column(Text, primary_key=True))
    report_id: Optional[int] = Field(
        default=None,
        sa_column=Column(BigInteger, ForeignKey("daily_reports.id", ondelete="SET NULL"), nullable=True),
    )
    sender: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    newsletter_source: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    subject: Optional[str] = Field(default=None, sa_column=Column(Text, nullable=True))
    received_at: Optional[datetime] = Field(default=None, sa_column=Column(DateTime(timezone=True), nullable=True))
    gmail_updated: bool = Field(
        default=False,
        sa_column=Column(Boolean, nullable=False, server_default="false"),
    )
    processed_at: Optional[datetime] = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=False, server_default=func.now()),
    )
