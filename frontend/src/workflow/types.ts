export type Json = string | number | boolean | null | Json[] | { [key: string]: Json };

export type ImportState = "pending" | "running" | "ready_for_review" | "reviewing" | "completed" | "failed" | "cancelled";

export interface ImportEntry {
  job_id: string;
  file_id: string;
  supplier_id?: string | null;
  original_filename?: string;
  content_type?: string;
  status: ImportState;
  created_at?: string;
  updated_at?: string;
  expected_items?: number | null;
  error_code: string | null;
  can_retry?: boolean;
}

export interface ImportJob extends ImportEntry {
  discovery_complete: boolean;
  registered_items: number;
  succeeded_items: number;
  failed_final_items: number;
  active_items: number;
  error_detail: string | null;
}

export interface ImportCreated {
  job_id: string;
  file_id: string;
  status: "pending";
}

export interface Page<T> {
  items: T[];
  next_cursor: string | null;
}

export interface Category {
  category_id: string;
  name: string;
}

export interface Supplier {
  supplier_id: string;
  display_name: string;
}

export interface PreviewAnchor {
  label: string;
  locator: Record<string, Json>;
}

export type LocateSource = (anchor: PreviewAnchor) => void;

export interface EvidenceClaim {
  claim_id: string;
  evidence_id: string;
  attribute_path: string;
  proposed_value: Json;
  verification_status: string;
  extraction_method: string;
  confidence: number | null;
  locator: Record<string, Json>;
  raw_text: string | null;
  review_only: boolean;
  review_issue_ids: string[];
}

export interface ReviewIssue {
  issue_id: string;
  code: string;
  field_path: string | null;
  message: string;
  observations: { raw_text: string | null; locator: Record<string, Json> }[];
}

export type DraftState = "pending_review" | "approved" | "rejected" | "superseded";

export interface Draft {
  draft_id: string;
  status: DraftState;
  rejection_reason: string | null;
  draft_payload: Record<string, Json>;
  claims: EvidenceClaim[];
  review_issues: ReviewIssue[];
  item_id?: string;
  item_locator?: string;
  next_claim_cursor?: string | null;
  change_set_id?: string | null;
}

export interface ImportException {
  item_id: string;
  item_locator: string;
  reason: string;
  error_code: string | null;
  review_issues: ReviewIssue[];
}

export interface BatchReview {
  job_id: string;
  drafts: Draft[];
  exceptions: ImportException[];
  next_cursor: string | null;
}

export interface BatchSummary {
  job_id: string;
  draft_count: number;
  exception_count: number;
  draft_status_counts: Record<DraftState, number>;
  exception_code_counts: { error_code: string | null; count: number }[];
}

export type ChangeKind = "create_product" | "update_product" | "create_variant" | "update_variant";
export type ChangeState = "proposed" | "approved" | "rejected" | "published" | "conflicted";

export interface Operation {
  field_path: string;
  new_value: Json;
  source_claim_ids: string[];
}

export interface Proposal {
  change_kind: ChangeKind;
  draft_id?: string;
  product_id?: string;
  variant_id?: string;
  expected_product_revision?: number;
  expected_variant_revision?: number;
  operations: Operation[];
}

export interface ReviewDecision {
  issue_id: string;
  disposition: "acknowledge" | "confirm_proposed_value" | "leave_unknown";
  note?: string;
}

export interface Change {
  change_set_id: string;
  change_kind: ChangeKind;
  draft_id: string | null;
  job_id?: string | null;
  product_id: string | null;
  variant_id: string | null;
  expected_product_revision: number | null;
  expected_variant_revision: number | null;
  operations: Operation[];
  status: ChangeState;
  approved_at: string | null;
  review_decisions: ReviewDecision[];
  rejection_reason: string | null;
  created_at?: string;
  published_at?: string | null;
  published_product_id?: string | null;
}

export interface PublishResult {
  change_set_id: string;
  product_id: string;
  new_product_revision: number;
  variant_id?: string | null;
  new_variant_revision?: number | null;
}

export interface ProductSummary {
  product_id: string;
  name: string;
  revision: number;
  category_id: string | null;
}

export interface ProductVariant {
  variant_id: string;
  revision: number;
  color_label: string | null;
  material_details: Json[];
  specifications: Record<string, Json>;
}

export interface ProductDetail extends ProductSummary {
  description: string | null;
  lifecycle_status: string;
  variants: ProductVariant[];
  supplier_identifiers: { raw_code: string; supplier_id: string; variant_id: string | null }[];
}

export interface ProductVersion {
  revision: number;
  snapshot: Record<string, Json>;
  created_at: string;
}

export interface MatchCandidate {
  product_id: string;
  product_revision: number;
  variant_id: string | null;
  variant_revision: number | null;
  name: string;
  reasons: { kind: "verified_supplier_code" | "exact_name"; claim_id: string; evidence_id: string }[];
  conflicts: { field: string; draft_value: Json; catalog_value: Json; claim_id: string; evidence_id: string }[];
}

export interface DraftMatches {
  candidates: MatchCandidate[];
  ambiguous: boolean;
  truncated: boolean;
  source_conflicts: string[];
  source_claims_truncated: boolean;
  supplier_code_pattern: SupplierCodePattern | null;
  supplier_code_patterns?: SupplierCodePattern[];
}

interface SupplierCodePattern {
  prefix: string;
  digit_width: number;
  sample_count: number;
  sample_truncated: boolean;
  matches_input: boolean | null;
}

export const changeNames: Record<ChangeKind, string> = {
  create_product: "Create product",
  update_product: "Update product",
  create_variant: "Create variant",
  update_variant: "Update variant",
};

const fieldNames: Record<string, string> = {
  name: "Product name",
  description: "Description",
  category_id: "Category",
  lifecycle_status: "Lifecycle status",
  color_label: "Color",
  material_details: "Material composition",
  specifications: "Specifications",
  supplier_identifier: "Supplier code",
  supplier_code: "Supplier code",
  skus: "SKUs",
};

export function fieldName(field: string): string {
  return fieldNames[field] ?? words(field);
}

export function words(text: string): string {
  const readable = text.replaceAll("_", " ");
  return readable.charAt(0).toUpperCase() + readable.slice(1);
}

export function formatValue(value: unknown): string {
  if (value === undefined || value === null || value === "") return "—";
  if (typeof value === "string" || typeof value === "number") return String(value);
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (Array.isArray(value)) {
    return value.length ? value.map(formatValue).join(", ") : "—";
  }
  if (typeof value === "object") {
    const record = value as Record<string, unknown>;
    if (typeof record.composition_text === "string") return record.composition_text;
    if (typeof record.raw_code === "string") return record.raw_code;
    return Object.entries(record).map(([key, item]) => `${fieldName(key)}: ${formatValue(item)}`).join(" · ") || "—";
  }
  return "—";
}

export function formatFieldValue(field: string, value: unknown, categories?: ReadonlyMap<string, string>): string {
  if (field === "category_id" && typeof value === "string") return categories?.get(value) ?? value;
  return formatValue(value);
}

export function draftName(draft: Draft): string {
  const name = draft.draft_payload.name;
  if (typeof name === "string" && name.trim()) return name;
  const card = draft.review_issues.find((issue) => issue.code === "product_card_source_values");
  const cell = card?.observations[0]?.locator.cell;
  return typeof cell === "string" ? `Product card ${cell}` : "Untitled draft";
}

export function changeName(change: Change): string {
  const value = change.operations.find((op) => op.field_path === "name")?.new_value;
  return typeof value === "string" && value ? value : changeNames[change.change_kind];
}

export function isInProgress(status: ImportState): boolean {
  return status === "pending" || status === "running";
}

export function canReview(status: ImportState): boolean {
  return status === "ready_for_review" || status === "reviewing" || status === "completed";
}
