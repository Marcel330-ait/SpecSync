"""Tenant-scoped records for the Wish Pool and authorised supplier conversations."""

from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from ..models import Base


class Customer(Base):
    __tablename__ = "customers"
    __table_args__ = (
        sa.UniqueConstraint("company_id", "customer_id"),
        sa.UniqueConstraint("company_id", "gmail_connection_id", "display_name", name="uq_customer_gmail_sender"),
        sa.ForeignKeyConstraint(
            ["company_id", "gmail_connection_id"],
            ["channel_connections.company_id", "channel_connections.connection_id"],
            name="fk_customer_gmail_connection",
        ),
    )

    customer_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, server_default=sa.text("gen_random_uuid()"))
    company_id: Mapped[UUID] = mapped_column(sa.Uuid, sa.ForeignKey("companies.company_id"))
    gmail_connection_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    display_name: Mapped[str] = mapped_column(sa.Text)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.func.now())


class ChannelConnection(Base):
    __tablename__ = "channel_connections"
    __table_args__ = (
        sa.UniqueConstraint("company_id", "connection_id"),
        sa.UniqueConstraint("company_id", "provider", "external_account_id"),
        sa.CheckConstraint("status IN ('active','revoked')"),
        sa.CheckConstraint(
            "(provider = 'gmail') = (gmail_owner_id IS NOT NULL)", name="ck_gmail_channel_private_owner"
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "gmail_owner_id"],
            ["company_members.company_id", "company_members.user_id"],
            name="fk_gmail_channel_private_owner",
        ),
    )

    connection_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, server_default=sa.text("gen_random_uuid()"))
    company_id: Mapped[UUID] = mapped_column(sa.Uuid, sa.ForeignKey("companies.company_id"))
    provider: Mapped[str] = mapped_column(sa.Text)
    external_account_id: Mapped[str] = mapped_column(sa.Text)
    gmail_owner_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    status: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'active'"))
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.func.now())


class SupplierChannelConsent(Base):
    __tablename__ = "supplier_channel_consents"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["company_id", "connection_id"], ["channel_connections.company_id", "channel_connections.connection_id"]
        ),
        sa.ForeignKeyConstraint(["company_id", "supplier_id"], ["suppliers.company_id", "suppliers.supplier_id"]),
        sa.ForeignKeyConstraint(
            ["company_id", "authorized_by"], ["company_members.company_id", "company_members.user_id"]
        ),
    )

    company_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    connection_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    supplier_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    authorized_by: Mapped[UUID] = mapped_column(sa.Uuid)
    opted_in: Mapped[bool] = mapped_column(sa.Boolean)
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.func.now())


class Conversation(Base):
    __tablename__ = "conversations"
    __table_args__ = (
        sa.UniqueConstraint("company_id", "conversation_id"),
        sa.UniqueConstraint("company_id", "conversation_id", "connection_id"),
        sa.UniqueConstraint("connection_id", "external_thread_id"),
        sa.ForeignKeyConstraint(
            ["company_id", "connection_id"], ["channel_connections.company_id", "channel_connections.connection_id"]
        ),
        sa.ForeignKeyConstraint(["company_id", "customer_id"], ["customers.company_id", "customers.customer_id"]),
        sa.ForeignKeyConstraint(["company_id", "supplier_id"], ["suppliers.company_id", "suppliers.supplier_id"]),
        sa.CheckConstraint("num_nonnulls(customer_id, supplier_id) = 1"),
    )

    conversation_id: Mapped[UUID] = mapped_column(
        sa.Uuid, primary_key=True, server_default=sa.text("gen_random_uuid()")
    )
    company_id: Mapped[UUID] = mapped_column(sa.Uuid)
    connection_id: Mapped[UUID] = mapped_column(sa.Uuid)
    external_thread_id: Mapped[str] = mapped_column(sa.Text)
    customer_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    supplier_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.func.now())


class ChannelMessage(Base):
    __tablename__ = "channel_messages"
    __table_args__ = (
        sa.UniqueConstraint("company_id", "message_id"),
        sa.UniqueConstraint("connection_id", "provider_message_id"),
        sa.ForeignKeyConstraint(
            ["company_id", "conversation_id", "connection_id"],
            ["conversations.company_id", "conversations.conversation_id", "conversations.connection_id"],
        ),
        sa.CheckConstraint("direction IN ('inbound','outbound')"),
        sa.Index("idx_channel_messages_thread", "company_id", "conversation_id", "created_at", "message_id"),
    )

    message_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, server_default=sa.text("gen_random_uuid()"))
    company_id: Mapped[UUID] = mapped_column(sa.Uuid)
    conversation_id: Mapped[UUID] = mapped_column(sa.Uuid)
    connection_id: Mapped[UUID] = mapped_column(sa.Uuid)
    provider_message_id: Mapped[str] = mapped_column(sa.Text)
    payload_sha256: Mapped[str | None] = mapped_column(sa.String(64))
    direction: Mapped[str] = mapped_column(sa.Text)
    body_text: Mapped[str] = mapped_column(sa.Text)
    provider_details: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    received_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    sent_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.func.now())


class MessageAttachment(Base):
    __tablename__ = "message_attachments"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["company_id", "message_id"], ["channel_messages.company_id", "channel_messages.message_id"]
        ),
        sa.ForeignKeyConstraint(["company_id", "file_id"], ["source_files.company_id", "source_files.file_id"]),
    )

    company_id: Mapped[UUID] = mapped_column(sa.Uuid)
    message_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)
    file_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True)


class WishRequest(Base):
    __tablename__ = "wish_requests"
    __table_args__ = (
        sa.UniqueConstraint("company_id", "wish_id"),
        sa.UniqueConstraint("company_id", "origin_message_id"),
        sa.UniqueConstraint("company_id", "sourcing_task_id", name="uq_wish_requests_sourcing_task"),
        sa.ForeignKeyConstraint(["company_id", "customer_id"], ["customers.company_id", "customers.customer_id"]),
        sa.ForeignKeyConstraint(
            ["company_id", "origin_message_id"], ["channel_messages.company_id", "channel_messages.message_id"]
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "sourcing_task_id"],
            ["agent_tasks.company_id", "agent_tasks.task_id"],
            name="fk_wish_requests_sourcing_task",
        ),
        sa.CheckConstraint("jsonb_typeof(request_details) = 'object'"),
        sa.CheckConstraint(
            "status IN ('new','searching','waiting_for_supplier','waiting_for_verification','ready_for_review','resolved','closed')"
        ),
        sa.Index("idx_wish_requests_company", "company_id", "created_at", "wish_id"),
    )

    wish_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, server_default=sa.text("gen_random_uuid()"))
    company_id: Mapped[UUID] = mapped_column(sa.Uuid)
    customer_id: Mapped[UUID] = mapped_column(sa.Uuid)
    origin_message_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    sourcing_task_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    description: Mapped[str] = mapped_column(sa.Text)
    request_details: Mapped[dict[str, Any]] = mapped_column(JSONB, server_default=sa.text("'{}'::jsonb"))
    status: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'new'"))
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.func.now())
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.func.now())


class WishCandidate(Base):
    __tablename__ = "wish_candidates"
    __table_args__ = (
        sa.ForeignKeyConstraint(["company_id", "wish_id"], ["wish_requests.company_id", "wish_requests.wish_id"]),
        sa.ForeignKeyConstraint(["company_id", "product_id"], ["products.company_id", "products.product_id"]),
        sa.ForeignKeyConstraint(
            ["company_id", "product_id", "variant_id"],
            ["product_variants.company_id", "product_variants.product_id", "product_variants.variant_id"],
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "suggested_by_user"], ["company_members.company_id", "company_members.user_id"]
        ),
        sa.CheckConstraint("status IN ('candidate','verified','rejected')"),
        sa.CheckConstraint("num_nonnulls(suggested_by_user, suggested_by_agent) = 1"),
        sa.CheckConstraint("variant_id IS NULL OR product_id IS NOT NULL"),
        sa.Index("idx_wish_candidates_wish", "company_id", "wish_id", "created_at", "candidate_id"),
    )

    candidate_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, server_default=sa.text("gen_random_uuid()"))
    company_id: Mapped[UUID] = mapped_column(sa.Uuid)
    wish_id: Mapped[UUID] = mapped_column(sa.Uuid)
    product_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    variant_id: Mapped[UUID | None] = mapped_column(sa.Uuid)
    suggested_by_user: Mapped[UUID | None] = mapped_column(sa.Uuid)
    suggested_by_agent: Mapped[str | None] = mapped_column(sa.Text)
    notes: Mapped[str | None] = mapped_column(sa.Text)
    status: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'candidate'"))
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.func.now())


class SupplierInquiry(Base):
    __tablename__ = "supplier_inquiries"
    __table_args__ = (
        sa.UniqueConstraint("company_id", "inquiry_id"),
        sa.UniqueConstraint("company_id", "wish_id", "supplier_id"),
        sa.UniqueConstraint("company_id", "outbound_idempotency_key"),
        sa.ForeignKeyConstraint(["company_id", "wish_id"], ["wish_requests.company_id", "wish_requests.wish_id"]),
        sa.ForeignKeyConstraint(["company_id", "supplier_id"], ["suppliers.company_id", "suppliers.supplier_id"]),
        sa.ForeignKeyConstraint(
            ["company_id", "conversation_id"], ["conversations.company_id", "conversations.conversation_id"]
        ),
        sa.CheckConstraint("status IN ('draft','authorized','sent','failed','cancelled')"),
    )

    inquiry_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, server_default=sa.text("gen_random_uuid()"))
    company_id: Mapped[UUID] = mapped_column(sa.Uuid)
    wish_id: Mapped[UUID] = mapped_column(sa.Uuid)
    supplier_id: Mapped[UUID] = mapped_column(sa.Uuid)
    conversation_id: Mapped[UUID] = mapped_column(sa.Uuid)
    outbound_idempotency_key: Mapped[str] = mapped_column(sa.Text)
    status: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'draft'"))
    message_body: Mapped[str] = mapped_column(sa.Text)
    sent_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.func.now())


class SupplierQuote(Base):
    __tablename__ = "supplier_quotes"
    __table_args__ = (
        sa.UniqueConstraint("company_id", "message_id"),
        sa.ForeignKeyConstraint(["company_id", "supplier_id"], ["suppliers.company_id", "suppliers.supplier_id"]),
        sa.ForeignKeyConstraint(["company_id", "wish_id"], ["wish_requests.company_id", "wish_requests.wish_id"]),
        sa.ForeignKeyConstraint(
            ["company_id", "inquiry_id"], ["supplier_inquiries.company_id", "supplier_inquiries.inquiry_id"]
        ),
        sa.ForeignKeyConstraint(
            ["company_id", "message_id"], ["channel_messages.company_id", "channel_messages.message_id"]
        ),
        sa.CheckConstraint("price_amount >= 0"),
        sa.CheckConstraint("currency ~ '^[A-Z]{3}$'"),
        sa.CheckConstraint("verification_status IN ('unverified','verified','rejected')"),
        sa.Index("idx_supplier_quotes_wish", "company_id", "wish_id", "created_at", "quote_id"),
    )

    quote_id: Mapped[UUID] = mapped_column(sa.Uuid, primary_key=True, server_default=sa.text("gen_random_uuid()"))
    company_id: Mapped[UUID] = mapped_column(sa.Uuid)
    supplier_id: Mapped[UUID] = mapped_column(sa.Uuid)
    wish_id: Mapped[UUID] = mapped_column(sa.Uuid)
    inquiry_id: Mapped[UUID] = mapped_column(sa.Uuid)
    message_id: Mapped[UUID] = mapped_column(sa.Uuid)
    price_amount: Mapped[Decimal] = mapped_column(sa.Numeric(18, 4))
    currency: Mapped[str] = mapped_column(sa.String(3))
    verification_status: Mapped[str] = mapped_column(sa.Text, server_default=sa.text("'unverified'"))
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), server_default=sa.func.now())
