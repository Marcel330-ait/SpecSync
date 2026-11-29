# Document import

SpecSync accepts structured CSV and XLSX, text PDFs, scanned PDFs, and single-frame PNG or JPEG files through `POST /api/v1/imports`. Uploads use the existing immutable source, durable job, and review workflow. The worker generates drafts and source claims. A reviewer authorizes any publication through a change set.

## Supplier XLSX workbooks

The Excel parser looks for recognizable English and Chinese column labels after introductory rows. It supports multiple visible worksheets, one- or two-row headers, merged header groups, and repeated headers that reorder columns. Each field cites its actual sheet, row, cell, and header cells.

Text identifiers retain leading zeros. Numeric identifiers, formula cells, competing values, and unclear merged data appear in review with the original cell values or formula text. The parser leaves the ambiguous fields out of the draft. It preserves other fields on the same row and avoids carrying a product name or material across an uncertain merge. Literal alternatives are marked as review-only claims. [SpreadsheetML merged cells](https://learn.microsoft.com/en-us/dotnet/api/documentformat.openxml.spreadsheet.mergecell?view=openxml-3.0.1) · [SpreadsheetML formulas](https://learn.microsoft.com/en-us/dotnet/api/documentformat.openxml.spreadsheet.cellformula?view=openxml-3.0.1)

Upload one XLSX up to 1 GiB (1,073,741,824 bytes) per job. The service streams the multipart body into disk-backed staging, verifies the saved original and returns a single import job. Discovery reads the worksheets independently of embedded JPEG and PNG media. It uses a guarded structural ZIP view, keeps a bounded row window and groups discovered items into 100-item worker chunks. Batch review opens after all chunks reach a terminal state and shows a single batch summary. Upload and processing use the same original for the life of the job, including when an eligible job is retried.

The complex path supports 16 worksheets, 100,000 review items across the workbook, up to 100,030 significant row positions and 64 significant column positions per sheet, and 2 million stored values or formulas. Actual merge extents count toward the layout. Style-only empty rows and cells preserve their physical coordinates while staying outside the data budget. The structural archive has a separate expansion budget of 192 MiB and allows up to 2 GiB of declared image data independently. The worksheet parser skips these image bytes. Canonical workbooks retain a fallback streaming path for up to 100,000 data rows with visible, unmerged sheets and canonical headers on row one.

Visual line sheets can have one `STYLE`, `CODE`, `SIZE` group, or multiple groups on the same physical row. The literal code is a review-only claim. Size and price values, hyperlinks and formula expressions remain source observations, and sections without an unambiguous literal code appear as exceptions. Product identity and image association remain explicit reviewer decisions.

Headerless photo catalogs can contain several product cards per row, with each card's `Material`, `Size`, and `SKU` labels inside a single multiline cell. Each card keeps its own worksheet and cell evidence for review. Clear size lists and explicitly stated composition can be selected during review. The supplier SKU stays with the source evidence, and a reviewer confirms the product name and any image association.

The original image gallery lists up to eight JPEG and PNG parts per page and renders a preview for the selected picture at up to 640 pixels on its longest side. It supports originals up to 16 MiB, 25 million pixels and 6,000 pixels on the longest side. **Download original image** saves the embedded bytes intact. Supported drawing anchors identify a worksheet and cell for manual review. On local filesystems with stable file identifiers and change times, gallery requests and cell excerpts reuse verification of the same stored file version. Original workbook downloads above 50 MiB use the browser's file picker and stream to the selected file in supported Chrome and Edge versions.

## Supplier PDF tables

Text PDFs can contain ruled tables with explicit product headings on each page, or two clearly separated labeled product blocks on the same page. The parser reads each page independently. It joins wrapped text within a bounded cell and shows page coordinates for the extracted fields. [PDFium coordinate API](https://pypdfium2.readthedocs.io/en/stable/python_api.html#get-charbox)

Duplicate columns, text that crosses cell boundaries, and continuations without reliable headings appear in review. When independent, clearly bounded cells contain competing literal values, the reviewer can select a cited option. A page whose rows cannot be located safely is kept as a review exception with the available source observations.

Local OCR supports closed, ruled tables with recognizable headers in scanned PDF pages and standalone PNG or JPEG images. The worker detects the grid from a bounded raster, clears the rules on a derivative and checks word positions against the original cell boundaries. Each recognized row produces a separate draft, and values assigned through OCR stay available for manual confirmation. The usual labeled-image parser handles images without a recognized grid. Borderless tables and unanchored layouts require manual inspection.

## Labeled documents

Put each product in a separate block beginning with an explicit product name. Use one labeled field per line. Both English and Simplified Chinese labels are supported. For example, use `Name` or `商品名称`, `Supplier code` or `供应商货号`, `Color` or `颜色`, and `Material` or `面料成分`.

```text
Name: Harbor Field Jacket
Supplier code: FX-042
Color: Navy
Material: 70% Cotton 30% Linen

Name: Harbor Rain Shell
Supplier code: FX-042
Color: Charcoal
```

A product block stays on one page. Optional fields such as `Description` can be omitted. Pass `supplier_id` with the upload to make the supplier code available for verified lookup and publication. Missing composition remains unknown. When a block repeats a field with two different values, the import review reports a conflict for that block. Other readable blocks remain available.

The worker reads embedded PDF text page by page with PDFium. It rasterizes pages without text for OCR. On mixed pages with eligible embedded image regions, the local OCR path associates a literal field only when its position supports a headed cell or a clearly labeled product. Image-derived fields remain review-only and uncovered image regions can surface as review exceptions. Review claims report the extraction method, literal text and source location. Local OCR also supplies normalized region coordinates and its reported score when available. Free-form documents and real handwriting still need broader evaluation. [PDFium text and rendering interfaces](https://pypdfium2.readthedocs.io/en/stable/python_api.html)

PDF and image discovery is limited to 20 MiB per file. PDFs may have up to 100 pages, including a shared budget of 10 scanned or mixed pages sent to OCR. Each image may have up to 12 million pixels and a longest side of 6,000 pixels. Limits and unreadable blocks appear in the job or batch review.

## Vision providers

The worker's default `auto` mode uses local Tesseract if it is on PATH. The Compose worker includes English and Simplified Chinese OCR. Local OCR keeps the original and its derivative image bytes on the host.

Use this configuration to run the native Windows worker against Tesseract installed in a WSL distribution named `SpecSync-Docker`.

```powershell
.\infrastructure\Set-LocalEnvironment.ps1
$env:SPECSYNC_VISION_PROVIDER = 'tesseract'
$env:SPECSYNC_TESSERACT_COMMAND_JSON = '["wsl.exe","-d","SpecSync-Docker","--","/usr/bin/tesseract"]'
$env:SPECSYNC_TESSERACT_LANG = 'eng+chi_sim'
uv run --locked python -m specsync.worker
```

Set `SPECSYNC_VISION_PROVIDER=disabled` to turn off image transcription. If OCR is unavailable, a standalone image or entirely scanned PDF can be retried from the saved original after an operator enables a provider. Mixed PDFs can still yield drafts for their text pages, and the skipped pages appear as review exceptions.

An opt-in adapter accepts an OpenAI Responses-compatible endpoint. Configure `SPECSYNC_VISION_PROVIDER=openai-responses`, `SPECSYNC_VISION_ENDPOINT` and `SPECSYNC_VISION_MODEL`, with `SPECSYNC_VISION_API_KEY` if required. The worker sends accepted image bytes or rasterized scanned pages to that endpoint and requests a bounded, structured transcription. It grants the model zero tools and discards material fields produced by model-only transcription. The publication service independently enforces this restriction. Local OCR and deterministic text can provide literal material evidence for human review. Use only an endpoint approved for those documents. [Image input](https://developers.openai.com/api/docs/guides/images-vision) · [Responses API](https://developers.openai.com/api/reference/resources/responses/methods/create)

Tests cover the remote adapter's request and response contract on a local fixture server. Live external model quality remains unmeasured.

## Review matching candidates

After the batch reaches `ready_for_review`, use its review endpoint to read drafts and then call `GET /api/v1/imports/{job_id}/drafts/{draft_id}/candidates`. The response includes product and variant IDs, current revisions, the reason for each match and any differences in comparable fields. It can include several candidates for a reused supplier code.

Matching uses verified supplier-code history from the same company, optionally supplemented by exact published product name. The advisory `supplier_code_patterns` list can report multiple series from up to 50 distinct verified codes for the selected supplier, in normalized-code order. A series needs at least five samples with a consistent prefix and digit width. The API retains `supplier_code_pattern` for clients that expect a single uniform format. Candidate responses can flag ambiguity, truncation and source inconsistencies. Product and variant IDs in an amendment are chosen explicitly by the reviewer. The candidate endpoint is read-only.

## Resolve uncertain fields

The batch review includes `review_issues` for drafts and exceptions. A draft can contain usable claims alongside uncertain fields. A review-only claim can be cited in a proposal after the reviewer checks it against the original.

The approver submits a decision for every issue on the draft when calling `POST /api/v1/changesets/{change_set_id}/approve`. Use `confirm_proposed_value` for an explicit operation on the flagged field, `leave_unknown` to omit the field from this change, or `acknowledge` for an issue without an associated field. A manual correction of a non-material field can include an explicit value and a reviewer note when there is no matching extracted claim. Composition always requires a valid citation to the literal source. A proposal that leaves a field unknown makes no change to an existing value on that field.

```json
{
  "review_decisions": [
    {
      "issue_id": "ISSUE_ID_FROM_BATCH_REVIEW",
      "disposition": "leave_unknown",
      "note": "The supplier sheet contains two conflicting composition values."
    }
  ]
}
```

Approval records the decisions and checks their source again at publication. A change set with unresolved issues cannot be approved. Existing approvals for drafts without issues continue to use the same endpoint with an empty body.

When a temporary vision error exhausts worker retries, an operator can requeue the same original.

```powershell
uv run --locked python -m specsync.worker --retry-job JOB_UUID --company-id COMPANY_UUID
```
