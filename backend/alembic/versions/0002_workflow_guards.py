"""Enforce M1 idempotency, checkpointing, and record integrity."""

from alembic import op

revision = "0002_workflow_guards"
down_revision = "0001_core"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE import_jobs ADD COLUMN error_code text, ADD COLUMN error_detail text")
    op.execute(
        """
        ALTER TABLE import_items ADD COLUMN unit_payload jsonb NOT NULL DEFAULT '{}'::jsonb, ADD CONSTRAINT ck_import_items_unit_payload CHECK (jsonb_typeof(unit_payload) = 'object')
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX uq_product_drafts_import_item ON product_drafts(company_id, import_item_id) WHERE import_item_id IS NOT NULL
        """
    )
    op.execute(
        """
        ALTER TABLE change_sets ADD COLUMN draft_id uuid, ADD CONSTRAINT fk_change_sets_draft FOREIGN KEY (company_id, draft_id) REFERENCES product_drafts(company_id, draft_id)
        """
    )
    op.execute(
        """
        CREATE UNIQUE INDEX uq_product_versions_change_set ON product_versions(company_id, change_set_id) WHERE change_set_id IS NOT NULL
        """
    )
    op.execute("ALTER TABLE outbox_events ADD COLUMN available_at timestamptz NOT NULL DEFAULT now()")
    op.execute("DROP INDEX idx_outbox_unpublished")
    op.execute(
        """
        CREATE INDEX idx_outbox_unpublished ON outbox_events(available_at, created_at) WHERE published_at IS NULL
        """
    )
    op.execute(
        """
        CREATE FUNCTION specsync_reject_mutation() RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            RAISE EXCEPTION 'This record is append-only' USING ERRCODE = '55000';
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE FUNCTION specsync_protect_source_file() RETURNS trigger
        LANGUAGE plpgsql
        AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                RAISE EXCEPTION 'Source originals have independent retention' USING ERRCODE = '55000';
            END IF;
            IF (NEW.file_id, NEW.company_id, NEW.supplier_id, NEW.original_filename,
                NEW.content_type, NEW.byte_size, NEW.sha256, NEW.object_key, NEW.uploaded_by, NEW.created_at)
                IS DISTINCT FROM
               (OLD.file_id, OLD.company_id, OLD.supplier_id, OLD.original_filename,
                OLD.content_type, OLD.byte_size, OLD.sha256, OLD.object_key, OLD.uploaded_by, OLD.created_at)
               OR (OLD.state = 'available'
                   AND (NEW.state, NEW.available_at) IS DISTINCT FROM (OLD.state, OLD.available_at))
            THEN
                RAISE EXCEPTION 'Source identity and available originals are immutable' USING ERRCODE = '55000';
            END IF;
            RETURN NEW;
        END;
        $$
        """
    )
    op.execute(
        """
        CREATE TRIGGER protect_source_files
        BEFORE UPDATE OR DELETE ON source_files
        FOR EACH ROW EXECUTE FUNCTION specsync_protect_source_file()
        """
    )
    op.execute(
        """
        CREATE TRIGGER append_only_source_evidence
        BEFORE UPDATE OR DELETE ON source_evidence
        FOR EACH ROW EXECUTE FUNCTION specsync_reject_mutation()
        """
    )
    op.execute(
        """
        CREATE TRIGGER append_only_product_versions
        BEFORE UPDATE OR DELETE ON product_versions
        FOR EACH ROW EXECUTE FUNCTION specsync_reject_mutation()
        """
    )
    op.execute(
        """
        CREATE TRIGGER append_only_variant_versions
        BEFORE UPDATE OR DELETE ON variant_versions
        FOR EACH ROW EXECUTE FUNCTION specsync_reject_mutation()
        """
    )
    op.execute(
        """
        CREATE TRIGGER append_only_published_claim_links
        BEFORE UPDATE OR DELETE ON published_claim_links
        FOR EACH ROW EXECUTE FUNCTION specsync_reject_mutation()
        """
    )
    op.execute(
        """
        CREATE TRIGGER append_only_audit_logs
        BEFORE UPDATE OR DELETE ON audit_logs
        FOR EACH ROW EXECUTE FUNCTION specsync_reject_mutation()
        """
    )


def downgrade() -> None:
    op.execute("DROP TRIGGER append_only_source_evidence ON source_evidence")
    op.execute("DROP TRIGGER append_only_product_versions ON product_versions")
    op.execute("DROP TRIGGER append_only_variant_versions ON variant_versions")
    op.execute("DROP TRIGGER append_only_published_claim_links ON published_claim_links")
    op.execute("DROP TRIGGER append_only_audit_logs ON audit_logs")
    op.execute("DROP TRIGGER protect_source_files ON source_files")
    op.execute("DROP FUNCTION specsync_reject_mutation()")
    op.execute("DROP FUNCTION specsync_protect_source_file()")
    op.execute("DROP INDEX idx_outbox_unpublished")
    op.execute("ALTER TABLE outbox_events DROP COLUMN available_at")
    op.execute(
        """
        CREATE INDEX idx_outbox_unpublished ON outbox_events(created_at) WHERE published_at IS NULL
        """
    )
    op.execute("DROP INDEX uq_product_versions_change_set")
    op.execute("ALTER TABLE change_sets DROP COLUMN draft_id")
    op.execute("DROP INDEX uq_product_drafts_import_item")
    op.execute("ALTER TABLE import_items DROP COLUMN unit_payload")
    op.execute("ALTER TABLE import_jobs DROP COLUMN error_code, DROP COLUMN error_detail")
