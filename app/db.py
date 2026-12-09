from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    create_engine,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

from app.config import settings


def now():
    return datetime.now(UTC)


engine = create_engine(
    settings.url(), pool_pre_ping=True, connect_args={"connect_timeout": 4}, hide_parameters=True
)
Session = sessionmaker(engine, expire_on_commit=False)


class Base(DeclarativeBase):
    type_annotation_map = {datetime: DateTime(timezone=True), dict: JSONB, list: JSONB}
    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)


class Merchant(Base):
    __tablename__ = "merchants"
    external_id: Mapped[str] = mapped_column(unique=True)
    name: Mapped[str]
    partner_type: Mapped[str]
    vertical: Mapped[str]
    currency: Mapped[str] = mapped_column(String(3), default="INR")
    freshness_threshold_minutes: Mapped[int]
    last_source_version: Mapped[int] = mapped_column(BigInteger, default=0)
    last_attempted_at: Mapped[datetime | None]
    last_successful_sync_at: Mapped[datetime | None]
    last_complete_sync_at: Mapped[datetime | None]
    is_active: Mapped[bool] = mapped_column(default=True)


class Item(Base):
    __tablename__ = "catalog_items"
    __table_args__ = (
        UniqueConstraint("merchant_id", "external_id"),
        CheckConstraint("price_minor >= 0", name="positive_price"),
        CheckConstraint("stock_quantity >= 0", name="positive_stock"),
        Index("published_catalog", "merchant_id", "is_active", "publication_status", "external_id"),
    )
    merchant_id: Mapped[UUID] = mapped_column(ForeignKey("merchants.id"))
    external_id: Mapped[str]
    name: Mapped[str]
    description: Mapped[str | None]
    category: Mapped[str | None]
    price_minor: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str]
    stock_quantity: Mapped[int | None]
    is_available: Mapped[bool]
    is_active: Mapped[bool] = mapped_column(default=True)
    publication_status: Mapped[str] = mapped_column(default="published")
    attributes: Mapped[dict]
    content_hash: Mapped[str]
    source_version: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(default=now)
    updated_at: Mapped[datetime] = mapped_column(default=now, onupdate=now)


class Run(Base):
    __tablename__ = "sync_runs"
    __table_args__ = (
        UniqueConstraint("merchant_id", "request_id"),
        Index("run_history", "merchant_id", "started_at"),
    )
    merchant_id: Mapped[UUID] = mapped_column(ForeignKey("merchants.id"))
    request_id: Mapped[str]
    source_version: Mapped[int] = mapped_column(BigInteger)
    request_hash: Mapped[str]
    sync_mode: Mapped[str]
    status: Mapped[str] = mapped_column(default="processing")
    summary: Mapped[dict] = mapped_column(default=dict)
    response: Mapped[dict | None]
    http_status: Mapped[int | None]
    started_at: Mapped[datetime] = mapped_column(default=now)
    completed_at: Mapped[datetime | None]
    duration_ms: Mapped[int | None]


class Event(Base):
    __tablename__ = "dead_letter_events"
    __table_args__ = (Index("pending_events", "status", "created_at"),)
    sync_run_id: Mapped[UUID] = mapped_column(ForeignKey("sync_runs.id"), index=True)
    external_id: Mapped[str | None]
    error_code: Mapped[str]
    errors: Mapped[list]
    field_path: Mapped[str]
    raw_payload: Mapped[dict]
    status: Mapped[str] = mapped_column(default="pending")
    retry_count: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(default=now)


class Gap(Base):
    __tablename__ = "schema_gaps"
    sync_run_id: Mapped[UUID] = mapped_column(ForeignKey("sync_runs.id"), index=True)
    field_path: Mapped[str] = mapped_column(index=True)
    observed_type: Mapped[str]
    severity: Mapped[str]
    occurrence_count: Mapped[int]


class Attempt(Base):
    __tablename__ = "replay_attempts"
    event_id: Mapped[UUID] = mapped_column(ForeignKey("dead_letter_events.id"), index=True)
    status: Mapped[str]
    reason: Mapped[str | None]
    attempted_at: Mapped[datetime] = mapped_column(default=now)
