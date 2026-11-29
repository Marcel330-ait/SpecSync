import { ArrowRight, Plus, Search } from "lucide-react";
import { useMemo, useState } from "react";
import type { FormEvent } from "react";
import { Link, useNavigate } from "react-router-dom";

import { Empty, ErrorNotice, route, useMutation, useRead } from "./shared";
import type {
  Category, Change, ChangeKind, Draft, DraftMatches, EvidenceClaim, Json, MatchCandidate, Operation,
  Page, ProductDetail, ProductSummary, ProductVariant, Proposal,
} from "./types";
import { changeNames, fieldName, formatValue, words } from "./types";

const productFields = ["name", "description", "category_id", "lifecycle_status"];
const variantFields = ["color_label", "material_details", "specifications"];
const allowedFields: Record<ChangeKind, string[]> = {
  create_product: [...productFields, ...variantFields, "supplier_identifier", "skus"],
  update_product: [...productFields, "supplier_identifier"],
  create_variant: [...variantFields, "supplier_identifier", "skus"],
  update_variant: [...variantFields, "supplier_identifier"],
};
const manualFields = new Set(["name", "description", "color_label"]);
const maxLength = (field: string) => field === "description" ? 10000 : 300;

function exactJson(first: Json | undefined, second: Json | undefined): boolean {
  if (first === second) return true;
  if (Array.isArray(first) && Array.isArray(second)) {
    return first.length === second.length && first.every((value, index) => exactJson(value, second[index]));
  }
  if (first && second && typeof first === "object" && typeof second === "object" && !Array.isArray(first) && !Array.isArray(second)) {
    return Object.keys(first).length === Object.keys(second).length &&
      Object.keys(first).every((key) => exactJson(first[key], second[key]));
  }
  return false;
}

function eligibleClaim(claim: EvidenceClaim): boolean {
  return !["rejected", "conflicting"].includes(claim.verification_status) &&
    (claim.attribute_path !== "material_details" || claim.extraction_method !== "vision_ai");
}

export function catalogValue(product: ProductDetail | null, variant: ProductVariant | undefined, field: string) {
  if (!product) return undefined;
  if (field === "supplier_identifier") {
    return product.supplier_identifiers.filter((entry) => variant ? entry.variant_id === variant.variant_id : !entry.variant_id);
  }
  if (variant && field in variant) return variant[field as keyof ProductVariant];
  return field in product ? product[field as keyof ProductDetail] : undefined;
}

function CandidateOptions({ jobId, draftId, onSelect }: { jobId: string; draftId: string; onSelect: (item: MatchCandidate) => void }) {
  const [open, setOpen] = useState(false);
  const matches = useRead<DraftMatches>(open ? `/imports/${jobId}/drafts/${draftId}/candidates?limit=10` : null);
  const legacyPattern = matches.data?.supplier_code_pattern;
  const patterns = matches.data?.supplier_code_patterns ?? (legacyPattern ? [legacyPattern] : []);
  return (
    <div className="wf-candidates">
      <button className="button secondary" type="button" aria-expanded={open} onClick={() => setOpen(!open)}>
        <Search size={16} aria-hidden="true" />{open ? "Hide catalog candidates" : "Find catalog candidates"}
      </button>
      {open ? (
        <section className="wf-candidate-results" aria-label="Catalog candidates">
          <ErrorNotice error={matches.error} />
          {matches.error ? <button className="button secondary" type="button" onClick={matches.refresh}>Retry candidates</button> : null}
          {matches.loading ? <p className="wf-muted" role="status">Looking up catalog records…</p> : null}
          {matches.data ? (
            <>
              {matches.data.ambiguous ? <p className="wf-notice">Multiple catalog candidates require a manual choice.</p> : null}
              {matches.data.truncated || matches.data.source_claims_truncated ? <p className="wf-muted">This candidate list is limited. Search the catalog for other targets.</p> : null}
              {matches.data.source_conflicts.length ? <p className="wf-muted">Source conflicts in {matches.data.source_conflicts.map(fieldName).join(", ")}.</p> : null}
              {patterns.length ? (
                <div>
                  <p>Observed supplier code formats</p>
                  <ul className="wf-muted">
                    {patterns.map((pattern) => (
                      <li key={`${pattern.prefix}:${pattern.digit_width}`}>
                        <strong>{pattern.prefix}</strong> followed by {pattern.digit_width} digits · {pattern.sample_count} verified examples
                        {pattern.matches_input ? " · Same format as this draft" : ""}
                      </li>
                    ))}
                  </ul>
                  {patterns.some((pattern) => pattern.sample_truncated) ? <p className="wf-muted">Formats are based on a limited sample of supplier history.</p> : null}
                </div>
              ) : null}
              {matches.data.candidates.length ? (
                <ul className="wf-options">
                  {matches.data.candidates.map((candidate) => (
                    <li key={`${candidate.product_id}:${candidate.variant_id ?? "product"}`}>
                      <div>
                        <Link to={`/products/${candidate.product_id}`} className="wf-text-link">{candidate.name}</Link>
                        <p className="wf-muted">Revision {candidate.product_revision} · {candidate.reasons.map((reason) => words(reason.kind)).join(", ")}</p>
                        {candidate.conflicts.length ? (
                          <ul className="wf-conflicts">
                            {candidate.conflicts.map((conflict) => <li key={conflict.field}>{fieldName(conflict.field)} · Catalog {formatValue(conflict.catalog_value)} · Draft {formatValue(conflict.draft_value)}</li>)}
                          </ul>
                        ) : null}
                      </div>
                      <button className="button secondary" type="button" onClick={() => onSelect(candidate)}>Use as target</button>
                    </li>
                  ))}
                </ul>
              ) : <Empty>No matching catalog records were returned.</Empty>}
            </>
          ) : null}
        </section>
      ) : null}
    </div>
  );
}

interface Choice {
  mode: "omit" | "manual" | "claim";
  value: string;
}

function choicesFor(draft: Draft, field: string, claims: EvidenceClaim[]): Choice {
  const value = draft.draft_payload[field];
  const claim = claims.find((option) => !option.review_only && exactJson(option.proposed_value, value));
  if (claim) return { mode: "claim", value: claim.claim_id };
  return { mode: "omit", value: "" };
}

export function ProposalForm({ draft, jobId }: { draft: Draft; jobId: string }) {
  const navigate = useNavigate();
  const [kind, setKind] = useState<ChangeKind>("create_product");
  const [productId, setProductId] = useState("");
  const [variantId, setVariantId] = useState("");
  const [categoryId, setCategoryId] = useState("");
  const [query, setQuery] = useState("");
  const [submittedQuery, setSubmittedQuery] = useState<string | null>(null);
  const [edits, setEdits] = useState<Record<string, Choice>>({});
  const [validation, setValidation] = useState("");
  const mutation = useMutation();
  const allowCategory = kind === "create_product" || kind === "update_product";
  const categories = useRead<Category[]>(allowCategory ? "/categories" : null);

  const search = useRead<Page<ProductSummary>>(submittedQuery === null || kind === "create_product"
    ? null : route("/products", { q: submittedQuery, limit: "10" }));
  const target = useRead<ProductDetail>(productId && kind !== "create_product" ? `/products/${productId}` : null);
  const variant = target.data?.variants.find((entry) => entry.variant_id === variantId);
  const claims = useMemo(() => {
    const grouped = new Map<string, EvidenceClaim[]>();
    for (const claim of draft.claims) {
      if (!eligibleClaim(claim)) continue;
      const known = grouped.get(claim.attribute_path) ?? [];
      known.push(claim);
      grouped.set(claim.attribute_path, known);
    }
    return grouped;
  }, [draft.claims]);
  const fields = allowedFields[kind].filter((field) => field !== "category_id" && (claims.has(field) || manualFields.has(field)));

  function useCandidate(candidate: MatchCandidate) {
    setKind(candidate.variant_id ? "update_variant" : "update_product");
    setProductId(candidate.product_id);
    setVariantId(candidate.variant_id ?? "");
    setCategoryId("");
    setValidation("");
  }

  function changeKind(next: ChangeKind) {
    setKind(next);
    setCategoryId("");
    setValidation("");
    if (next !== "update_variant") setVariantId("");
  }

  function changeChoice(field: string, choice: Choice) {
    setEdits((current) => ({ ...current, [field]: choice }));
    setValidation("");
  }

  function searchCatalog(event: FormEvent) {
    event.preventDefault();
    const trimmed = query.trim();
    if (trimmed === submittedQuery) search.refresh();
    else setSubmittedQuery(trimmed);
  }

  async function propose(event: FormEvent) {
    event.preventDefault();
    setValidation("");
    const operations: Operation[] = [];
    for (const field of fields) {
      const options = claims.get(field) ?? [];
      const choice = edits[field] ?? choicesFor(draft, field, options);
      if (choice.mode === "manual") {
        const value = choice.value.trim();
        if (!value) { setValidation(`Enter a value for ${fieldName(field).toLowerCase()} or omit the field.`); return; }
        operations.push({ field_path: field, new_value: value, source_claim_ids: [] });
      } else if (choice.mode === "claim") {
        const claim = options.find((option) => option.claim_id === choice.value);
        if (claim) operations.push({ field_path: field, new_value: claim.proposed_value, source_claim_ids: [claim.claim_id] });
      }
    }
    if (allowCategory && categoryId && (kind === "create_product" || categoryId !== target.data?.category_id)) {
      operations.push({ field_path: "category_id", new_value: categoryId, source_claim_ids: [] });
    }
    if (!operations.length) { setValidation("Choose at least one proposed field value."); return; }
    if (kind === "create_product" && !operations.some((operation) => operation.field_path === "name")) {
      setValidation("Choose or enter a product name."); return;
    }
    const proposal: Proposal = { change_kind: kind, draft_id: draft.draft_id, operations };
    if (kind !== "create_product") {
      if (!target.data) { setValidation("Select the existing catalog product to change."); return; }
      proposal.product_id = target.data.product_id;
      proposal.expected_product_revision = target.data.revision;
    }
    if (kind === "update_variant") {
      if (!variant) { setValidation("Select the existing variant to change."); return; }
      proposal.variant_id = variant.variant_id;
      proposal.expected_variant_revision = variant.revision;
    }
    const result = await mutation.send<Change>("/changesets", proposal);
    if (result) navigate(route(`/changes/${result.change_set_id}`, { job: jobId }));
  }

  return (
    <section className="wf-proposal" aria-labelledby="wf-propose-heading">
      <div className="wf-section-heading"><div><h3 id="wf-propose-heading">Prepare a change</h3><p>Choose a catalog target and the fields to submit for approval.</p></div></div>
      <CandidateOptions jobId={jobId} draftId={draft.draft_id} onSelect={useCandidate} />
      <label className="field wf-field">
        <span>Change type</span>
        <select value={kind} onChange={(event) => changeKind(event.target.value as ChangeKind)}>
          {Object.entries(changeNames).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
        </select>
      </label>
      {kind !== "create_product" ? (
        <section className="wf-target" aria-label="Catalog target">
          <form onSubmit={searchCatalog} className="wf-search">
            <label className="field wf-field"><span>Find existing product</span><input type="search" value={query} maxLength={300} placeholder="Product name or supplier code" onChange={(event) => setQuery(event.target.value)} /></label>
            <button className="button secondary" type="submit"><Search size={16} aria-hidden="true" /> Search</button>
          </form>
          <ErrorNotice error={search.error} />
          {search.loading ? <p className="wf-muted" role="status">Searching…</p> : null}
          {search.data ? search.data.items.length ? (
            <ul className="wf-options">
              {search.data.items.map((item) => (
                <li key={item.product_id}>
                  <span>{item.name} · Revision {item.revision}</span>
                  <button className="button secondary" type="button" aria-pressed={productId === item.product_id} onClick={() => { setProductId(item.product_id); setVariantId(""); setCategoryId(""); setValidation(""); }}>
                    {productId === item.product_id ? "Selected" : "Select product"}
                  </button>
                </li>
              ))}
            </ul>
          ) : <Empty>No catalog products match this search.</Empty> : null}
          {search.data?.next_cursor ? <p className="wf-muted">Showing the first 10 matches. Refine your search to find another product.</p> : null}
          <ErrorNotice error={target.error} />
          {target.error ? <button className="button secondary" type="button" onClick={target.refresh}>Reload target</button> : null}
          {target.loading ? <p className="wf-muted" role="status">Loading catalog target…</p> : null}
          {target.data ? <p className="wf-notice"><Link to={`/products/${target.data.product_id}`}>{target.data.name}</Link> · Base product revision {target.data.revision}</p> : null}
          {kind === "update_variant" && target.data ? (
            <label className="field wf-field">
              <span>Existing variant</span>
              <select value={variantId} onChange={(event) => { setVariantId(event.target.value); setValidation(""); }}>
                <option value="">Select a variant</option>
                {target.data.variants.map((entry) => <option key={entry.variant_id} value={entry.variant_id}>{entry.color_label || "Unnamed variant"} · Rev {entry.revision} · {entry.variant_id.slice(0, 8)}</option>)}
              </select>
            </label>
          ) : null}
        </section>
      ) : null}
      <form onSubmit={(event) => void propose(event)} className="wf-proposal-form">
        {allowCategory ? (
          <div className="wf-proposal-category">
            <label className="field wf-field">
              <span>Category</span>
              <select value={categoryId} onChange={(event) => { setCategoryId(event.target.value); setValidation(""); }}>
                <option value="">{kind === "update_product" ? "Keep current category" : "No category"}</option>
                {categories.data?.map((category) => <option key={category.category_id} value={category.category_id}>{category.name}</option>)}
              </select>
            </label>
            {kind === "create_product" && !categoryId ? <p className="wf-muted">An uncategorized proposal requires owner approval.</p> : null}
            {categories.loading ? <p className="wf-muted" role="status">Loading categories…</p> : null}
            <ErrorNotice error={categories.error} />
            {categories.error ? <button type="button" className="button secondary" onClick={categories.refresh}>Retry categories</button> : null}
          </div>
        ) : null}
        <div className="wf-scroll"><table className="data-table wf-table wf-diff">
          <thead><tr><th scope="col">Field</th><th scope="col">Catalog value</th><th scope="col">Proposed value</th></tr></thead>
          <tbody>{fields.map((field) => {
            const options = claims.get(field) ?? [];
            const choice = edits[field] ?? choicesFor(draft, field, options);
            return (
              <tr key={field}>
                <th scope="row">{fieldName(field)}</th>
                <td>{formatValue(catalogValue(kind === "create_product" ? null : target.data, variant, field))}</td>
                <td>
                  <select aria-label={`Proposed ${fieldName(field).toLowerCase()}`} value={choice.mode === "claim" ? choice.value : choice.mode} onChange={(event) => {
                    const value = event.target.value;
                    if (value === "manual") {
                      changeChoice(field, { mode: "manual", value: typeof draft.draft_payload[field] === "string" ? String(draft.draft_payload[field]) : "" });
                    } else if (value === "omit") changeChoice(field, { mode: "omit", value: "" });
                    else changeChoice(field, { mode: "claim", value });
                  }}>
                    <option value="omit">Omit field</option>
                    {options.map((claim) => <option key={claim.claim_id} value={claim.claim_id}>{formatValue(claim.proposed_value)}{claim.review_only ? " · Review option" : ""}</option>)}
                    {manualFields.has(field) ? <option value="manual">Enter correction…</option> : null}
                  </select>
                  {choice.mode === "manual" ? <textarea aria-label={`Correction for ${fieldName(field).toLowerCase()}`} value={choice.value} rows={field === "description" ? 3 : 1} maxLength={maxLength(field)} onChange={(event) => changeChoice(field, { mode: "manual", value: event.target.value })} /> : null}
                </td>
              </tr>
            );
          })}</tbody>
        </table></div>
        {validation ? <p className="error-banner" role="alert">{validation}</p> : null}
        <ErrorNotice error={mutation.error} />
        <button type="submit" className="button primary" disabled={mutation.busy}>
          <Plus size={16} aria-hidden="true" />{mutation.busy ? "Submitting…" : "Submit for approval"}<ArrowRight size={15} aria-hidden="true" />
        </button>
      </form>
    </section>
  );
}
