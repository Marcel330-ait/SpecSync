-- OPTIONAL P1 migration (do not implement in M1). Requires 001_core_schema.sql.
-- Supports authorized customer/supplier channels and Wish Pool without customer accounts.
BEGIN;
CREATE TABLE customers (
    customer_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id uuid NOT NULL REFERENCES companies(company_id),
    display_name text NOT NULL,
    notes text,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (company_id, customer_id)
);
CREATE TABLE channel_connections (
    connection_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id uuid NOT NULL REFERENCES companies(company_id),
    provider text NOT NULL, -- gmail, outlook, whatsapp_business, wecom, manual; adapters decide supported features
    external_account_id text NOT NULL,
    credential_secret_ref text, -- pointer to secret manager; NEVER a raw access token
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','active','revoked','error')),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (company_id, connection_id),
    UNIQUE (company_id, provider, external_account_id)
);
CREATE TABLE conversations (
    conversation_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id uuid NOT NULL REFERENCES companies(company_id),
    connection_id uuid NOT NULL,
    external_thread_id text,
    customer_id uuid,
    supplier_id uuid,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (company_id, connection_id) REFERENCES channel_connections(company_id, connection_id),
    FOREIGN KEY (company_id, customer_id) REFERENCES customers(company_id, customer_id),
    FOREIGN KEY (company_id, supplier_id) REFERENCES suppliers(company_id, supplier_id),
    CHECK (num_nonnulls(customer_id, supplier_id) = 1),
    UNIQUE (company_id, conversation_id),
    UNIQUE (company_id, conversation_id, connection_id)
);
CREATE UNIQUE INDEX uq_connection_thread ON conversations(connection_id, external_thread_id)
    WHERE external_thread_id IS NOT NULL;
CREATE TABLE channel_messages (
    message_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id uuid NOT NULL,
    conversation_id uuid NOT NULL,
    connection_id uuid NOT NULL,
    provider_message_id text,
    direction text NOT NULL CHECK (direction IN ('inbound','outbound')),
    body_text text,
    received_at timestamptz,
    sent_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (company_id, conversation_id, connection_id) REFERENCES conversations(company_id, conversation_id, connection_id),
    UNIQUE (company_id, message_id)
);
CREATE UNIQUE INDEX uq_provider_message ON channel_messages(connection_id, provider_message_id)
    WHERE provider_message_id IS NOT NULL;
CREATE TABLE message_attachments (
    company_id uuid NOT NULL,
    message_id uuid NOT NULL,
    file_id uuid NOT NULL,
    PRIMARY KEY (message_id, file_id),
    FOREIGN KEY (company_id, message_id) REFERENCES channel_messages(company_id, message_id),
    FOREIGN KEY (company_id, file_id) REFERENCES source_files(company_id, file_id)
);
CREATE TABLE wish_requests (
    wish_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id uuid NOT NULL REFERENCES companies(company_id),
    customer_id uuid NOT NULL,
    origin_message_id uuid,
    description text NOT NULL,
    request_details jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(request_details) = 'object'),
    status text NOT NULL DEFAULT 'new'
        CHECK (status IN ('new','searching','waiting_for_supplier','waiting_for_verification','ready_for_review','resolved','closed')),
    assigned_to uuid,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (company_id, customer_id) REFERENCES customers(company_id, customer_id),
    FOREIGN KEY (company_id, origin_message_id) REFERENCES channel_messages(company_id, message_id),
    FOREIGN KEY (company_id, assigned_to) REFERENCES company_members(company_id, user_id),
    UNIQUE (company_id, wish_id)
);
CREATE TABLE wish_candidates (
    candidate_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id uuid NOT NULL,
    wish_id uuid NOT NULL,
    product_id uuid,
    variant_id uuid,
    suggested_by_user uuid,
    suggested_by_agent text,
    notes text,
    status text NOT NULL DEFAULT 'candidate'
        CHECK (status IN ('candidate','verified','rejected')),
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (company_id, wish_id) REFERENCES wish_requests(company_id, wish_id),
    FOREIGN KEY (company_id, product_id) REFERENCES products(company_id, product_id),
    FOREIGN KEY (company_id, product_id, variant_id) REFERENCES product_variants(company_id, product_id, variant_id),
    FOREIGN KEY (company_id, suggested_by_user) REFERENCES company_members(company_id, user_id),
    CHECK (suggested_by_user IS NOT NULL OR suggested_by_agent IS NOT NULL),
    CHECK (variant_id IS NULL OR product_id IS NOT NULL)
);
CREATE TABLE supplier_inquiries (
    inquiry_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id uuid NOT NULL,
    wish_id uuid NOT NULL,
    supplier_id uuid NOT NULL,
    conversation_id uuid,
    outbound_idempotency_key text NOT NULL,
    status text NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft','authorized','sent','failed','cancelled')),
    message_body text NOT NULL,
    sent_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (company_id, wish_id) REFERENCES wish_requests(company_id, wish_id),
    FOREIGN KEY (company_id, supplier_id) REFERENCES suppliers(company_id, supplier_id),
    FOREIGN KEY (company_id, conversation_id) REFERENCES conversations(company_id, conversation_id),
    UNIQUE (company_id, outbound_idempotency_key),
    UNIQUE (company_id, inquiry_id)
);
CREATE TABLE supplier_quotes (
    quote_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    company_id uuid NOT NULL,
    supplier_id uuid NOT NULL,
    wish_id uuid,
    inquiry_id uuid,
    message_id uuid,
    variant_id uuid,
    price_amount numeric(18,4) NOT NULL CHECK (price_amount >= 0),
    currency char(3) NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
    minimum_quantity numeric(16,3),
    valid_from date,
    valid_until date,
    scope_notes text,  -- quantity, fabric, terms, new vs existing orders, etc.
    verification_status text NOT NULL DEFAULT 'unverified'
        CHECK (verification_status IN ('unverified','verified','rejected')),
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (company_id, supplier_id) REFERENCES suppliers(company_id, supplier_id),
    FOREIGN KEY (company_id, wish_id) REFERENCES wish_requests(company_id, wish_id),
    FOREIGN KEY (company_id, inquiry_id) REFERENCES supplier_inquiries(company_id, inquiry_id),
    FOREIGN KEY (company_id, message_id) REFERENCES channel_messages(company_id, message_id),
    FOREIGN KEY (company_id, variant_id) REFERENCES product_variants(company_id, variant_id),
    CHECK (valid_until IS NULL OR valid_from IS NULL OR valid_until >= valid_from)
);
COMMIT;
