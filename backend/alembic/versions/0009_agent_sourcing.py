"""Add the Wish Pool and durable mock channel records."""

from alembic import op

revision = "0009_agent_sourcing"
down_revision = "0008_agent_runtime"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE customers (
            customer_id UUID DEFAULT gen_random_uuid() NOT NULL,
            company_id UUID NOT NULL,
            display_name TEXT NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            PRIMARY KEY (customer_id),
            UNIQUE (company_id, customer_id),
            FOREIGN KEY(company_id) REFERENCES companies (company_id)
        )
        """)
    op.execute("""
        CREATE TABLE channel_connections (
            connection_id UUID DEFAULT gen_random_uuid() NOT NULL,
            company_id UUID NOT NULL,
            provider TEXT NOT NULL,
            external_account_id TEXT NOT NULL,
            status TEXT DEFAULT 'active' NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            PRIMARY KEY (connection_id),
            UNIQUE (company_id, connection_id),
            UNIQUE (company_id, provider, external_account_id),
            CHECK (status IN ('active','revoked')),
            FOREIGN KEY(company_id) REFERENCES companies (company_id)
        )
        """)
    op.execute("""
        CREATE TABLE supplier_channel_consents (
            company_id UUID NOT NULL,
            connection_id UUID NOT NULL,
            supplier_id UUID NOT NULL,
            authorized_by UUID NOT NULL,
            opted_in BOOLEAN NOT NULL,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            PRIMARY KEY (company_id, connection_id, supplier_id),
            FOREIGN KEY(company_id, connection_id) REFERENCES channel_connections (company_id, connection_id),
            FOREIGN KEY(company_id, supplier_id) REFERENCES suppliers (company_id, supplier_id),
            FOREIGN KEY(company_id, authorized_by) REFERENCES company_members (company_id, user_id)
        )
        """)
    op.execute("""
        CREATE TABLE conversations (
            conversation_id UUID DEFAULT gen_random_uuid() NOT NULL,
            company_id UUID NOT NULL,
            connection_id UUID NOT NULL,
            external_thread_id TEXT NOT NULL,
            customer_id UUID,
            supplier_id UUID,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            PRIMARY KEY (conversation_id),
            UNIQUE (company_id, conversation_id),
            UNIQUE (company_id, conversation_id, connection_id),
            UNIQUE (connection_id, external_thread_id),
            FOREIGN KEY(company_id, connection_id) REFERENCES channel_connections (company_id, connection_id),
            FOREIGN KEY(company_id, customer_id) REFERENCES customers (company_id, customer_id),
            FOREIGN KEY(company_id, supplier_id) REFERENCES suppliers (company_id, supplier_id),
            CHECK (num_nonnulls(customer_id, supplier_id) = 1)
        )
        """)
    op.execute("""
        CREATE TABLE channel_messages (
            message_id UUID DEFAULT gen_random_uuid() NOT NULL,
            company_id UUID NOT NULL,
            conversation_id UUID NOT NULL,
            connection_id UUID NOT NULL,
            provider_message_id TEXT NOT NULL,
            payload_sha256 VARCHAR(64),
            direction TEXT NOT NULL,
            body_text TEXT NOT NULL,
            received_at TIMESTAMP WITH TIME ZONE,
            sent_at TIMESTAMP WITH TIME ZONE,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            PRIMARY KEY (message_id),
            UNIQUE (company_id, message_id),
            UNIQUE (connection_id, provider_message_id),
            FOREIGN KEY(company_id, conversation_id, connection_id) REFERENCES conversations (company_id, conversation_id, connection_id),
            CHECK (direction IN ('inbound','outbound'))
        )
        """)
    op.execute(
        "CREATE INDEX idx_channel_messages_thread ON channel_messages (company_id, conversation_id, created_at, message_id)"
    )
    op.execute("""
        CREATE TABLE message_attachments (
            company_id UUID NOT NULL,
            message_id UUID NOT NULL,
            file_id UUID NOT NULL,
            PRIMARY KEY (message_id, file_id),
            FOREIGN KEY(company_id, message_id) REFERENCES channel_messages (company_id, message_id),
            FOREIGN KEY(company_id, file_id) REFERENCES source_files (company_id, file_id)
        )
        """)
    op.execute("""
        CREATE TABLE wish_requests (
            wish_id UUID DEFAULT gen_random_uuid() NOT NULL,
            company_id UUID NOT NULL,
            customer_id UUID NOT NULL,
            origin_message_id UUID,
            description TEXT NOT NULL,
            request_details JSONB DEFAULT '{}'::jsonb NOT NULL,
            status TEXT DEFAULT 'new' NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            updated_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            PRIMARY KEY (wish_id),
            UNIQUE (company_id, wish_id),
            UNIQUE (company_id, origin_message_id),
            FOREIGN KEY(company_id, customer_id) REFERENCES customers (company_id, customer_id),
            FOREIGN KEY(company_id, origin_message_id) REFERENCES channel_messages (company_id, message_id),
            CHECK (jsonb_typeof(request_details) = 'object'),
            CHECK (status IN ('new','searching','waiting_for_supplier','waiting_for_verification','ready_for_review','resolved','closed'))
        )
        """)
    op.execute("CREATE INDEX idx_wish_requests_company ON wish_requests (company_id, created_at, wish_id)")
    op.execute("""
        CREATE TABLE wish_candidates (
            candidate_id UUID DEFAULT gen_random_uuid() NOT NULL,
            company_id UUID NOT NULL,
            wish_id UUID NOT NULL,
            product_id UUID,
            variant_id UUID,
            suggested_by_user UUID,
            suggested_by_agent TEXT,
            notes TEXT,
            status TEXT DEFAULT 'candidate' NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            PRIMARY KEY (candidate_id),
            FOREIGN KEY(company_id, wish_id) REFERENCES wish_requests (company_id, wish_id),
            FOREIGN KEY(company_id, product_id) REFERENCES products (company_id, product_id),
            FOREIGN KEY(company_id, product_id, variant_id) REFERENCES product_variants (company_id, product_id, variant_id),
            FOREIGN KEY(company_id, suggested_by_user) REFERENCES company_members (company_id, user_id),
            CHECK (status IN ('candidate','verified','rejected')),
            CHECK (num_nonnulls(suggested_by_user, suggested_by_agent) = 1),
            CHECK (variant_id IS NULL OR product_id IS NOT NULL)
        )
        """)
    op.execute(
        "CREATE INDEX idx_wish_candidates_wish ON wish_candidates (company_id, wish_id, created_at, candidate_id)"
    )
    op.execute("""
        CREATE TABLE supplier_inquiries (
            inquiry_id UUID DEFAULT gen_random_uuid() NOT NULL,
            company_id UUID NOT NULL,
            wish_id UUID NOT NULL,
            supplier_id UUID NOT NULL,
            conversation_id UUID NOT NULL,
            outbound_idempotency_key TEXT NOT NULL,
            status TEXT DEFAULT 'draft' NOT NULL,
            message_body TEXT NOT NULL,
            sent_at TIMESTAMP WITH TIME ZONE,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            PRIMARY KEY (inquiry_id),
            UNIQUE (company_id, inquiry_id),
            UNIQUE (company_id, wish_id, supplier_id),
            UNIQUE (company_id, outbound_idempotency_key),
            FOREIGN KEY(company_id, wish_id) REFERENCES wish_requests (company_id, wish_id),
            FOREIGN KEY(company_id, supplier_id) REFERENCES suppliers (company_id, supplier_id),
            FOREIGN KEY(company_id, conversation_id) REFERENCES conversations (company_id, conversation_id),
            CHECK (status IN ('draft','authorized','sent','failed','cancelled'))
        )
        """)
    op.execute("""
        CREATE TABLE supplier_quotes (
            quote_id UUID DEFAULT gen_random_uuid() NOT NULL,
            company_id UUID NOT NULL,
            supplier_id UUID NOT NULL,
            wish_id UUID NOT NULL,
            inquiry_id UUID NOT NULL,
            message_id UUID NOT NULL,
            price_amount NUMERIC(18, 4) NOT NULL,
            currency VARCHAR(3) NOT NULL,
            verification_status TEXT DEFAULT 'unverified' NOT NULL,
            created_at TIMESTAMP WITH TIME ZONE DEFAULT now() NOT NULL,
            PRIMARY KEY (quote_id),
            UNIQUE (company_id, message_id),
            FOREIGN KEY(company_id, supplier_id) REFERENCES suppliers (company_id, supplier_id),
            FOREIGN KEY(company_id, wish_id) REFERENCES wish_requests (company_id, wish_id),
            FOREIGN KEY(company_id, inquiry_id) REFERENCES supplier_inquiries (company_id, inquiry_id),
            FOREIGN KEY(company_id, message_id) REFERENCES channel_messages (company_id, message_id),
            CHECK (price_amount >= 0),
            CHECK (currency ~ '^[A-Z]{3}$'),
            CHECK (verification_status IN ('unverified','verified','rejected'))
        )
        """)
    op.execute("CREATE INDEX idx_supplier_quotes_wish ON supplier_quotes (company_id, wish_id, created_at, quote_id)")


def downgrade() -> None:
    op.drop_table("supplier_quotes")
    op.drop_table("supplier_inquiries")
    op.drop_table("wish_candidates")
    op.drop_table("wish_requests")
    op.drop_table("message_attachments")
    op.drop_table("channel_messages")
    op.drop_table("conversations")
    op.drop_table("supplier_channel_consents")
    op.drop_table("channel_connections")
    op.drop_table("customers")
