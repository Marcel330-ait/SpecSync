"""Create the v0.4 core schema and import progress view."""

from alembic import op

revision = "0001_core"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")
    op.execute(
        """
        CREATE TABLE companies (
            company_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            name text NOT NULL CHECK (length(btrim(name)) > 0),
            created_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE TABLE app_users (
            user_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            auth_subject text NOT NULL UNIQUE,
            display_name text NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )
    op.execute(
        """
        CREATE TABLE company_members (
            company_id uuid NOT NULL REFERENCES companies(company_id),
            user_id uuid NOT NULL REFERENCES app_users(user_id),
            role text NOT NULL CHECK (role IN ('owner','manager','employee')),
            status text NOT NULL DEFAULT 'active' CHECK (status IN ('active','suspended')),
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (company_id, user_id)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE categories (
            category_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            company_id uuid NOT NULL REFERENCES companies(company_id),
            name text NOT NULL CHECK (length(btrim(name)) > 0),
            UNIQUE (company_id, category_id),
            UNIQUE (company_id, name)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE member_category_grants (
            company_id uuid NOT NULL,
            user_id uuid NOT NULL,
            category_id uuid NOT NULL,
            can_publish boolean NOT NULL DEFAULT false,
            granted_by uuid NOT NULL,
            granted_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (company_id, user_id, category_id),
            FOREIGN KEY (company_id, user_id) REFERENCES company_members(company_id, user_id),
            FOREIGN KEY (company_id, granted_by) REFERENCES company_members(company_id, user_id),
            FOREIGN KEY (company_id, category_id) REFERENCES categories(company_id, category_id)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE suppliers (
            supplier_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            company_id uuid NOT NULL REFERENCES companies(company_id),
            display_name text NOT NULL CHECK (length(btrim(display_name)) > 0),
            notes text,
            created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (company_id, supplier_id)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE source_files (
            file_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            company_id uuid NOT NULL REFERENCES companies(company_id),
            supplier_id uuid,
            original_filename text NOT NULL,
            content_type text NOT NULL,
            byte_size bigint NOT NULL CHECK (byte_size >= 0),
            sha256 char(64) NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
            object_key text NOT NULL UNIQUE,
            state text NOT NULL DEFAULT 'staged' CHECK (state IN ('staged','available','failed')),
            uploaded_by uuid NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now(),
            available_at timestamptz,
            retention_until timestamptz,
            FOREIGN KEY (company_id, supplier_id) REFERENCES suppliers(company_id, supplier_id),
            FOREIGN KEY (company_id, uploaded_by) REFERENCES company_members(company_id, user_id),
            UNIQUE (company_id, file_id),
            CHECK (state <> 'available' OR available_at IS NOT NULL)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX idx_source_files_supplier ON source_files(company_id, supplier_id, created_at DESC)
        """
    )
    op.execute(
        """
        CREATE TABLE import_jobs (
            job_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            company_id uuid NOT NULL REFERENCES companies(company_id),
            file_id uuid NOT NULL,
            created_by uuid NOT NULL,
            status text NOT NULL DEFAULT 'pending'
                CHECK (status IN ('pending','running','ready_for_review','reviewing','completed','failed','cancelled')),
            discovery_complete boolean NOT NULL DEFAULT false,
            expected_items integer CHECK (expected_items IS NULL OR expected_items >= 0),
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            finished_processing_at timestamptz,
            FOREIGN KEY (company_id, file_id) REFERENCES source_files(company_id, file_id),
            FOREIGN KEY (company_id, created_by) REFERENCES company_members(company_id, user_id),
            UNIQUE (company_id, job_id)
        )
        """
    )
    op.execute("CREATE INDEX idx_import_jobs_status ON import_jobs(company_id, status, created_at)")
    op.execute(
        """
        CREATE TABLE import_chunks (
            chunk_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            company_id uuid NOT NULL,
            job_id uuid NOT NULL,
            chunk_key text NOT NULL,
            state text NOT NULL DEFAULT 'pending' CHECK (state IN ('pending','leased','succeeded','failed_final')),
            lease_generation bigint NOT NULL DEFAULT 0 CHECK (lease_generation >= 0),
            lease_owner text,
            lease_expires_at timestamptz,
            attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            max_attempts integer NOT NULL DEFAULT 5 CHECK (max_attempts >= 1),
            updated_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (company_id, job_id) REFERENCES import_jobs(company_id, job_id),
            UNIQUE (company_id, job_id, chunk_id),
            UNIQUE (job_id, chunk_key)
        )
        """
    )
    op.execute("CREATE INDEX idx_import_chunks_claim ON import_chunks(state, lease_expires_at)")
    op.execute(
        """
        CREATE TABLE import_items (
            item_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            company_id uuid NOT NULL,
            job_id uuid NOT NULL,
            chunk_id uuid,
            item_locator text NOT NULL,
            status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending','processing','succeeded','failed_final')),
            error_code text,
            error_detail text,
            updated_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (company_id, job_id) REFERENCES import_jobs(company_id, job_id),
            FOREIGN KEY (company_id, job_id, chunk_id) REFERENCES import_chunks(company_id, job_id, chunk_id),
            UNIQUE (company_id, item_id),
            UNIQUE (job_id, item_locator)
        )
        """
    )
    op.execute("CREATE INDEX idx_import_items_status ON import_items(job_id, status)")
    op.execute(
        """
        CREATE TABLE products (
            product_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            company_id uuid NOT NULL REFERENCES companies(company_id),
            category_id uuid,
            name text NOT NULL,
            description text,
            lifecycle_status text NOT NULL DEFAULT 'active'
                CHECK (lifecycle_status IN ('active','inactive','archived')),
            revision integer NOT NULL DEFAULT 1 CHECK (revision >= 1),
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            deleted_at timestamptz,
            FOREIGN KEY (company_id, category_id) REFERENCES categories(company_id, category_id),
            UNIQUE (company_id, product_id)
        )
        """
    )
    op.execute("CREATE INDEX idx_products_search ON products(company_id, name) WHERE deleted_at IS NULL")
    op.execute(
        """
        CREATE INDEX idx_products_deleted ON products(company_id, deleted_at) WHERE deleted_at IS NOT NULL
        """
    )
    op.execute(
        """
        CREATE TABLE product_variants (
            variant_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            company_id uuid NOT NULL,
            product_id uuid NOT NULL,
            color_label text,
            material_details jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(material_details) = 'array'),
            specifications jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(specifications) = 'object'),
            revision integer NOT NULL DEFAULT 1 CHECK (revision >= 1),
            status text NOT NULL DEFAULT 'active' CHECK (status IN ('active','inactive')),
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            deleted_at timestamptz,
            FOREIGN KEY (company_id, product_id) REFERENCES products(company_id, product_id),
            UNIQUE (company_id, variant_id),
            UNIQUE (company_id, product_id, variant_id)
        )
        """
    )
    op.execute("CREATE INDEX idx_variants_product ON product_variants(company_id, product_id)")
    op.execute(
        """
        CREATE TABLE skus (
            sku_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            company_id uuid NOT NULL,
            variant_id uuid NOT NULL,
            internal_sku_code text,
            size_label text,
            packaging_spec jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(packaging_spec) = 'object'),
            status text NOT NULL DEFAULT 'active' CHECK (status IN ('active','inactive')),
            FOREIGN KEY (company_id, variant_id) REFERENCES product_variants(company_id, variant_id),
            UNIQUE (company_id, sku_id)
        )
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX uq_company_sku_code ON skus(company_id, internal_sku_code)
            WHERE internal_sku_code IS NOT NULL
        """
    )
    op.execute(
        """
        CREATE TABLE supplier_identifiers (
            identifier_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            company_id uuid NOT NULL,
            supplier_id uuid NOT NULL,
            raw_code text NOT NULL,
            normalized_code text,
            product_id uuid,
            variant_id uuid,
            verification_status text NOT NULL DEFAULT 'unverified'
                CHECK (verification_status IN ('unverified','verified','rejected')),
            verified_by uuid,
            verified_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (company_id, supplier_id) REFERENCES suppliers(company_id, supplier_id),
            FOREIGN KEY (company_id, product_id) REFERENCES products(company_id, product_id),
            FOREIGN KEY (company_id, product_id, variant_id)
                REFERENCES product_variants(company_id, product_id, variant_id),
            FOREIGN KEY (company_id, verified_by) REFERENCES company_members(company_id, user_id),
            CHECK (variant_id IS NULL OR product_id IS NOT NULL),
            CHECK (verification_status <> 'verified' OR product_id IS NOT NULL),
            UNIQUE (company_id, identifier_id)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX idx_supplier_code_candidates ON supplier_identifiers(company_id, supplier_id, normalized_code)
        """
    )
    op.execute(
        """
        CREATE TABLE source_evidence (
            evidence_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            company_id uuid NOT NULL,
            file_id uuid NOT NULL,
            locator jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(locator) = 'object'),
            raw_text text,
            extraction_method text NOT NULL CHECK (extraction_method IN ('deterministic','ocr','vision_ai','manual')),
            created_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (company_id, file_id) REFERENCES source_files(company_id, file_id),
            UNIQUE (company_id, evidence_id)
        )
        """
    )
    op.execute("CREATE INDEX idx_evidence_file ON source_evidence(company_id, file_id)")
    op.execute("ALTER TABLE supplier_identifiers ADD COLUMN source_evidence_id uuid")
    op.execute(
        """
        ALTER TABLE supplier_identifiers
            ADD CONSTRAINT fk_identifier_source_evidence
            FOREIGN KEY (company_id, source_evidence_id) REFERENCES source_evidence(company_id, evidence_id)
        """
    )
    op.execute(
        """
        CREATE TABLE product_drafts (
            draft_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            company_id uuid NOT NULL REFERENCES companies(company_id),
            import_item_id uuid,
            created_by uuid,
            proposed_product_id uuid,
            proposed_variant_id uuid,
            draft_payload jsonb NOT NULL CHECK (jsonb_typeof(draft_payload) = 'object'),
            status text NOT NULL DEFAULT 'pending_review'
                CHECK (status IN ('pending_review','approved','rejected','superseded')),
            created_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (company_id, import_item_id) REFERENCES import_items(company_id, item_id),
            FOREIGN KEY (company_id, created_by) REFERENCES company_members(company_id, user_id),
            FOREIGN KEY (company_id, proposed_product_id) REFERENCES products(company_id, product_id),
            FOREIGN KEY (company_id, proposed_variant_id) REFERENCES product_variants(company_id, variant_id),
            FOREIGN KEY (company_id, proposed_product_id, proposed_variant_id)
                REFERENCES product_variants(company_id, product_id, variant_id),
            CHECK (proposed_variant_id IS NULL OR proposed_product_id IS NOT NULL),
            UNIQUE (company_id, draft_id)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE extracted_claims (
            claim_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            company_id uuid NOT NULL,
            draft_id uuid NOT NULL,
            evidence_id uuid NOT NULL,
            attribute_path text NOT NULL,
            proposed_value jsonb NOT NULL,
            confidence numeric(5,4) CHECK (confidence IS NULL OR (confidence BETWEEN 0 AND 1)),
            verification_status text NOT NULL DEFAULT 'unverified'
                CHECK (verification_status IN ('unverified','verified','rejected','conflicting')),
            created_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (company_id, draft_id) REFERENCES product_drafts(company_id, draft_id),
            FOREIGN KEY (company_id, evidence_id) REFERENCES source_evidence(company_id, evidence_id),
            UNIQUE (company_id, claim_id)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE change_sets (
            change_set_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            company_id uuid NOT NULL REFERENCES companies(company_id),
            change_kind text NOT NULL CHECK (change_kind IN ('create_product','update_product','create_variant','update_variant')),
            product_id uuid,
            variant_id uuid,
            requested_by uuid NOT NULL,
            expected_product_revision integer CHECK (expected_product_revision IS NULL OR expected_product_revision >= 1),
            expected_variant_revision integer CHECK (expected_variant_revision IS NULL OR expected_variant_revision >= 1),
            operations jsonb NOT NULL CHECK (jsonb_typeof(operations) = 'array'),
            status text NOT NULL DEFAULT 'proposed'
                CHECK (status IN ('proposed','approved','rejected','published','conflicted')),
            approved_by uuid,
            approved_at timestamptz,
            published_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (company_id, product_id) REFERENCES products(company_id, product_id),
            FOREIGN KEY (company_id, product_id, variant_id)
                REFERENCES product_variants(company_id, product_id, variant_id),
            FOREIGN KEY (company_id, requested_by) REFERENCES company_members(company_id, user_id),
            FOREIGN KEY (company_id, approved_by) REFERENCES company_members(company_id, user_id),
            UNIQUE (company_id, change_set_id),
            CHECK (
              (change_kind = 'create_product' AND product_id IS NULL AND variant_id IS NULL AND expected_product_revision IS NULL)
              OR (change_kind <> 'create_product' AND product_id IS NOT NULL AND expected_product_revision IS NOT NULL)
            ),
            CHECK (variant_id IS NULL OR (change_kind = 'update_variant' AND expected_variant_revision IS NOT NULL)),
            CHECK (change_kind <> 'update_variant' OR variant_id IS NOT NULL),
            CHECK (change_kind = 'update_variant' OR (variant_id IS NULL AND expected_variant_revision IS NULL)),
            CHECK (status NOT IN ('approved','published') OR (approved_by IS NOT NULL AND approved_at IS NOT NULL))
        )
        """
    )
    op.execute("CREATE INDEX idx_change_sets_review ON change_sets(company_id, status, created_at)")
    op.execute(
        """
        CREATE TABLE product_versions (
            product_version_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            company_id uuid NOT NULL,
            product_id uuid NOT NULL,
            revision integer NOT NULL CHECK (revision >= 1),
            snapshot jsonb NOT NULL CHECK (jsonb_typeof(snapshot) = 'object'),
            change_set_id uuid,
            created_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (company_id, product_id) REFERENCES products(company_id, product_id),
            FOREIGN KEY (company_id, change_set_id) REFERENCES change_sets(company_id, change_set_id),
            UNIQUE (product_id, revision),
            UNIQUE (company_id, product_version_id)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE variant_versions (
            variant_version_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            company_id uuid NOT NULL,
            variant_id uuid NOT NULL,
            revision integer NOT NULL CHECK (revision >= 1),
            snapshot jsonb NOT NULL CHECK (jsonb_typeof(snapshot) = 'object'),
            change_set_id uuid,
            created_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (company_id, variant_id) REFERENCES product_variants(company_id, variant_id),
            FOREIGN KEY (company_id, change_set_id) REFERENCES change_sets(company_id, change_set_id),
            UNIQUE (variant_id, revision),
            UNIQUE (company_id, variant_version_id)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE published_claim_links (
            link_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            company_id uuid NOT NULL,
            product_version_id uuid,
            variant_version_id uuid,
            claim_id uuid NOT NULL,
            attribute_path text NOT NULL,
            FOREIGN KEY (company_id, product_version_id) REFERENCES product_versions(company_id, product_version_id),
            FOREIGN KEY (company_id, variant_version_id) REFERENCES variant_versions(company_id, variant_version_id),
            FOREIGN KEY (company_id, claim_id) REFERENCES extracted_claims(company_id, claim_id),
            CHECK (num_nonnulls(product_version_id, variant_version_id) = 1)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE agent_tasks (
            task_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            company_id uuid NOT NULL REFERENCES companies(company_id),
            requested_by uuid NOT NULL,
            task_goal text NOT NULL,
            status text NOT NULL DEFAULT 'queued'
                CHECK (status IN ('queued','running','waiting_for_review','succeeded','failed','cancelled')),
            current_step text,
            result_payload jsonb,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (company_id, requested_by) REFERENCES company_members(company_id, user_id),
            UNIQUE (company_id, task_id)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE outbox_events (
            event_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            company_id uuid NOT NULL REFERENCES companies(company_id),
            event_type text NOT NULL,
            aggregate_id uuid NOT NULL,
            payload jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(payload) = 'object'),
            created_at timestamptz NOT NULL DEFAULT now(),
            published_at timestamptz,
            delivery_attempts integer NOT NULL DEFAULT 0 CHECK (delivery_attempts >= 0)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX idx_outbox_unpublished ON outbox_events(created_at) WHERE published_at IS NULL
        """
    )
    op.execute(
        """
        CREATE TABLE idempotency_records (
            idempotency_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            company_id uuid NOT NULL REFERENCES companies(company_id),
            operation_scope text NOT NULL,
            idempotency_key text NOT NULL,
            request_sha256 char(64) NOT NULL CHECK (request_sha256 ~ '^[0-9a-f]{64}$'),
            status text NOT NULL DEFAULT 'in_progress' CHECK (status IN ('in_progress','succeeded','failed')),
            response_payload jsonb,
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (company_id, operation_scope, idempotency_key)
        )
        """
    )
    op.execute(
        """
        CREATE TABLE audit_logs (
            audit_id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
            company_id uuid NOT NULL REFERENCES companies(company_id),
            actor_user_id uuid,
            actor_agent text,
            action text NOT NULL,
            entity_type text NOT NULL,
            entity_id uuid,
            before_data jsonb,
            after_data jsonb,
            request_id text,
            occurred_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (company_id, actor_user_id) REFERENCES company_members(company_id, user_id),
            CHECK (actor_user_id IS NOT NULL OR actor_agent IS NOT NULL)
        )
        """
    )
    op.execute(
        """
        CREATE INDEX idx_audit_entity ON audit_logs(company_id, entity_type, entity_id, occurred_at DESC)
        """
    )
    op.execute(
        """
        CREATE VIEW import_job_progress AS
        SELECT j.company_id, j.job_id, j.status, j.discovery_complete, j.expected_items,
               count(i.item_id) AS registered_items,
               count(i.item_id) FILTER (WHERE i.status = 'succeeded') AS succeeded_items,
               count(i.item_id) FILTER (WHERE i.status = 'failed_final') AS failed_final_items,
               count(i.item_id) FILTER (WHERE i.status IN ('pending','processing')) AS active_items
        FROM import_jobs j
        LEFT JOIN import_items i ON (j.company_id = i.company_id AND j.job_id = i.job_id)
        GROUP BY j.company_id, j.job_id
        """
    )


def downgrade() -> None:
    op.execute("DROP VIEW import_job_progress")
    op.execute("ALTER TABLE supplier_identifiers DROP CONSTRAINT fk_identifier_source_evidence")
    op.execute("DROP TABLE audit_logs")
    op.execute("DROP TABLE idempotency_records")
    op.execute("DROP TABLE outbox_events")
    op.execute("DROP TABLE agent_tasks")
    op.execute("DROP TABLE published_claim_links")
    op.execute("DROP TABLE variant_versions")
    op.execute("DROP TABLE product_versions")
    op.execute("DROP TABLE change_sets")
    op.execute("DROP TABLE extracted_claims")
    op.execute("DROP TABLE product_drafts")
    op.execute("DROP TABLE source_evidence")
    op.execute("DROP TABLE supplier_identifiers")
    op.execute("DROP TABLE skus")
    op.execute("DROP TABLE product_variants")
    op.execute("DROP TABLE products")
    op.execute("DROP TABLE import_items")
    op.execute("DROP TABLE import_chunks")
    op.execute("DROP TABLE import_jobs")
    op.execute("DROP TABLE source_files")
    op.execute("DROP TABLE suppliers")
    op.execute("DROP TABLE member_category_grants")
    op.execute("DROP TABLE categories")
    op.execute("DROP TABLE company_members")
    op.execute("DROP TABLE app_users")
    op.execute("DROP TABLE companies")
    # pgcrypto may already be used by the host database.
