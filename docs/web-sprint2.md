# SpecSync Web workspace

The Web workspace uses the existing FastAPI API and PostgreSQL-backed import and publication pipeline. React owns presentation and request state. The API applies company scoping, write idempotency, category permissions, evidence rules and revision checks. Vite provides a same-origin proxy for local development and preview. A deployed build needs an HTTPS origin with `/api/v1` forwarded to FastAPI and SPA route fallback for the frontend.

| Workspace | Available operations |
| --- | --- |
| Overview | Live catalog, supplier, pending-draft and exceptional-import counts, plus recent imports and audit activity |
| Product catalog | Search by name or supplier reference, filter by supplier and category, page results, view variants, SKUs, originals and revision history |
| Import workspace | Choose a supplier, upload one or more supported originals, revisit persisted jobs, inspect progress and retry eligible failures |
| Batch review | Read full-batch counts across filtered pages, inspect candidate matches and evidence locators, submit a new-product, product-edit or variant proposal |
| Change review | Compare published baseline and proposal, choose required issue dispositions, approve, reject, publish and access publication history |
| Suppliers | View, search and create supplier records |
| Team | Workspace owners can list members, create employee or manager invitations, and revoke pending invitations |

The login endpoint issues a 30-minute bearer token for an active company membership. An operator can set the initial owner's scrypt-hashed password with `python -m specsync.bootstrap password USERNAME`. Sign-in accepts a JSON request up to 20 KiB, including streamed requests. Local sign-in attempts are rate-limited within each API process. Role and category checks continue to run on the server. Before network deployment, configure HTTPS, production identity and session management, and shared rate limits. Browser sign-out clears the local session.

## Invite a team member

Sign in as a workspace owner in the standard workspace and open **Team**. Enter a display name and the exact username the recipient will use, pick **Employee** or **Manager**, then select **Create invitation**. Copy the link and share it privately. The one-time link expires after 24 hours. Use **Revoke invitation** from the list to withdraw a pending link. A lost link can be replaced by revoking it and creating a new invitation.

The recipient opens the link, chooses a password of at least 12 characters, then signs in. The Team member list can be refreshed after acceptance. Grant manager approval categories separately with the existing bootstrap command.

## Isolated Excel demo

Start native PostgreSQL using the entry point in the [README](../README.md). In PowerShell 7, open a terminal at the repository root and prepare the separate demo database and object directory.

```powershell
. .\infrastructure\Set-LocalEnvironment.ps1
. .\benchmarks\Use-NativeBenchmark.ps1 -Database specsync_benchmark_web_demo
$env:DATABASE_URL = $env:SPECSYNC_BENCHMARK_DATABASE_URL
$env:SPECSYNC_STORAGE_DIR = Join-Path (Get-Location) '.local\source-files-web-demo'
uv run --locked alembic upgrade head
$demo = Join-Path '.local' ('web-demo-' + [guid]::NewGuid().ToString('N'))
uv run --locked python infrastructure/seed_web_demo.py --output $demo
uv run --locked uvicorn specsync.main:app --host 127.0.0.1 --port 18083 --no-access-log
```

In the worker terminal, apply the same first four environment lines and run the worker. For an Excel-only demo, the optional vision provider can be disabled. For scanned PDFs and images, configure the real local Tesseract or an approved vision provider as described in [Document import](document-import.md).

```powershell
$env:SPECSYNC_VISION_PROVIDER = 'disabled'
uv run --locked python -m specsync.worker
```

In the frontend terminal, set `SPECSYNC_API_ORIGIN` to `http://127.0.0.1:18083` and follow the npm startup commands in the [README](../README.md). The seed directory contains `seed.json` with generated demo-only credentials and the workbook path. It stays under Git-ignored `.local`. Each invocation creates a separate synthetic company in the demo database.

1. Sign in to the Web workspace with the seed company ID and employee account.
2. Open **Import workspace**, select the seeded supplier, upload `harbor-outerwear.xlsx`, and start the import. Return through the jobs list or reload the job URL to resume tracking.
3. After the worker finishes, open **Batch review** and inspect the Harbor Utility Jacket draft, original filename, cited cells and candidate matches. Submit a new-product proposal.
4. In a separate browser profile, sign in as the seed owner. Find the proposal under **Change review**. Inspect the proposed fields and any issue decisions, approve, and publish.
5. Search **Product catalog** for `HBR-240`, inspect the product and its variants, then open **Version history**. Review the original source and download it using an authenticated request.
6. Use the automated browser flow on a fresh seed to exercise request replay and the employee authorization boundary. Run the PostgreSQL integration tests to verify replay, stale lease fencing, transaction rollback, current-category authorization and the 90-day restore window.

### Browser verification

Run this against the isolated demo after starting its API, worker and Vite server. Use a fresh seed directory. The test simulates a lost upload response, signs in with two real accounts, verifies a scoped original download, and checks the cited cell in the workbook preview from both review pages. It verifies employee approval and publication denials, owner publication, and the mobile review layout. Worker retry mode also creates a synthetic PNG.

```powershell
. .\infrastructure\Set-LocalEnvironment.ps1
uv run --locked --with playwright==1.65.2 python frontend/tests/browser_flow.py `
  --seed-file .local/<seed-directory>/seed.json `
  --chrome-path 'C:\Program Files\Google\Chrome\Application\chrome.exe' `
  --screenshots-dir .local/web-demo-screenshots
```

To exercise a real worker configuration interruption, add `--exercise-worker-retry --retry-gate .local/<seed-directory>/ocr-ready` with the demo worker initially using `SPECSYNC_VISION_PROVIDER=disabled`. When the test reports the expected missing-provider failure, restart the same isolated worker with its local OCR provider and create the gate file. The test retries the existing job and verifies the OCR evidence against the saved original.

## Batch review client migration

`GET /imports/{job_id}/review` still returns `job_id`, `drafts` and `exceptions`. Its default now returns up to 25 combined results in stable source order. Pass `limit` (maximum 100) and follow `next_cursor` with the same `kind`, `status` and `error_code` until the cursor is absent. A cursor is scoped to its job and filters. Use `include_evidence=false` for list views. Use `/imports/{job_id}/drafts/{draft_id}` for selected draft evidence and follow `next_claim_cursor` with `claim_cursor` when present. The `/review/summary` response represents the whole batch independent of filters and pagination. Draft approval, rejection and exception completion continue to determine the status of the entire batch.

The current upload limits are 1 GiB (1,024 MiB) for XLSX, 50 MiB for CSV and 20 MiB for PDF, PNG and JPEG. Workbook layout, image dimensions, PDF page count and OCR limits also apply. Upload staging and original storage share the configured F-drive storage root in the native setup. Retry eligible discovery failures with the existing import job, which reuses the same immutable original and task identity. Retry a request whose reply was lost using the original idempotency key. [Large workbook workflow](document-import.md#supplier-xlsx-workbooks)

## Compare evidence with the original

In Batch review, use the original preview or open it from an individual evidence card. In Change review, expand a field's cited claims and open the same comparison. An Excel or CSV excerpt is read from the saved file and highlights the selected cell. Multiline Excel evidence also highlights the cited lines inside the cell when the extraction records them. The excerpt is limited to five rows and seven columns around the selected position. CSV excerpt requests accept originals up to 4 MiB and positions within the first 4,096 rows. XLSX excerpt requests use the guarded structural view and cover significant row positions through row 100,030. A workbook's formula appears as the original expression. Sources outside the preview budget remain available through the authenticated original download.

For XLSX originals, use **Show embedded images** in Import detail or Batch review. The gallery displays supported image anchors and serves the original JPEG or PNG part for preview and download. Use the page controls to find more images and the source anchors to decide placement during review.

PDF and image previews use the authenticated original and display next to the evidence. PDF rendering follows the cited page when one is recorded and draws one page at a time with a local PDF.js worker. The evidence card keeps the text, coordinates and method visible beside the file. See [PDF.js API](https://mozilla.github.io/pdf.js/api/), [Document import](document-import.md#resolve-uncertain-fields) and [Apparel evaluation](apparel-evaluation.md).

The review follow-up passed 119 PostgreSQL-backed tests and the production frontend build. Chrome verified workbook excerpts in both review roles, CSV selection on a narrow viewport, PDF page navigation, and PNG and JPEG previews. The synthetic OCR example left the low-score supplier code out of the proposal and retained the literal value for review. Both the native demo and Docker Compose backend started successfully with the existing migration head.

## Sprint 2 verification

- PostgreSQL 17.11 reached Alembic `0007_web_login`. The migration drift check, Ruff lint and format checks, and all 112 backend tests passed. The review suite uses 100,000 persisted import items. The rollback test injects a PostgreSQL constraint failure into publication and retries successfully with the same key once the constraint is lifted.
- Chrome verified the employee and owner sessions against a live FastAPI, worker and PostgreSQL instance. It recovered a lost upload reply, downloaded the unchanged Excel original, resumed an OCR job using the saved original, and found the published item, version and source in the catalog. It also verified supplier management, a persisted light theme, mobile navigation and API authorization failures.
- Vite built the frontend. Docker Compose built and started the backend, worker and a separate PostgreSQL instance with migrations applied.
- The two [local performance profiles](../benchmarks/README.md) measured 596.78 ms P95 across 5,000 exact lookups by 50 concurrent users and 98.007 s for 100,000 structured Excel rows with four workers. They use synthetic workloads on the local host.
- The [mixed team workload](../benchmarks/README.md#mixed-team-workload-verification) verified 50 authenticated employees querying the catalog during a 100,000-row import. During active import processing, 15,162 exact lookups succeeded with zero errors and a 455.68 ms P95. All rows reached review in 130.949 s. An employee proposal and owner publication in a separate synthetic company completed while the import was running, with the authorization and product version checks intact.

## Remaining work

- Evaluate authorized, masked supplier files to quantify accuracy across real sources, OCR quality, handwriting and conflicting identifiers. The [apparel evaluation](apparel-evaluation.md) records synthetic cases measured with a local OCR provider.
- Add enterprise identity integration, shared admission limits and object storage, and qualify deployment settings and representative load.
- Broaden supplier-specific parsing profiles and revision/source comparison workflows using operator feedback. The workspace uses the existing review and matching rules.
