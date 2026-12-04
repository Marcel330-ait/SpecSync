# SpecSync

SpecSync is a company-scoped apparel catalog and supplier-document intake application. The React and TypeScript workspace connects to a FastAPI modular monolith and a separate PostgreSQL-backed worker. See the [Web workspace and demo guide](docs/web-sprint2.md) and [document parsing and candidate matching](docs/document-import.md).

## Agentic workflow system

SpecSync assigns each request to a workflow and runs the required agent roles in a PostgreSQL-backed worker. FastAPI records the task and its execution engine. LangGraph manages conditional routing, human interrupts, and parallel supplier checks. The baseline Python dispatcher handles file intake and diagnostics.

```mermaid
flowchart LR
    Input["File, catalog request, or inquiry"] --> API["FastAPI"]
    API --> Queue[("PostgreSQL tasks")]
    Queue --> Worker["Worker"]
    Worker --> Baseline["Baseline steps"]
    Worker --> Graph["LangGraph StateGraph"]
    Baseline --> Tools["Role-scoped backend tools"]
    Graph --> Tools
    Graph -.-> Checkpoint[("Graph checkpoints")]
    Tools --> Result["Evidence, results, and proposals"]
    Result -->|Lookup or reply draft| Workspace["Workspace"]
    Result -->|Product change set| Review["Human review and catalog publication"]
    Worker -.-> Workshop["Agent Workshop event stream and replay"]
```

| Workflow | Engine | Outcome |
| --- | --- | --- |
| Supplier-file intake | Baseline | Parse the preserved original, surface field evidence and catalog candidates, and prepare a change set after explicit draft selection. |
| Natural-language product management | LangGraph | Return a lookup or prepare an edit. Ambiguous matches pause for a user selection. Authorized reviewers publish through the review API. |
| Gmail public sourcing | LangGraph | Check the company catalog first. On a miss, configured web search receives the public product query. The read-only Gmail pilot saves a reply draft for review. |
| Multi-supplier sourcing | LangGraph | Fan out across selected mock suppliers with `Send`, collect replies and timeouts, and stage a response for owner approval. |

The seven roles share a registry of typed, role-scoped tools. Models interpret requests or use the configured web-search capability. The worker rechecks membership and its lease before committing business effects and task state. LangGraph checkpoints persist workflow progress separately, so recovery reconciles the saved plan with authoritative business records.

Read the [system design and workflow diagrams](docs/langgraph-agent-graph.md), [architecture decision](docs/adr/0001-langgraph-agent-orchestration.md), and [engine comparison](docs/langgraph-comparison.md). The [runtime tests](tests/test_langgraph_runtime.py) and [Workshop tests](tests/test_agent_workshop.py) cover resume and event behavior.

## Run locally on Windows

Run from the repository root in PowerShell 7. The scripts use PostgreSQL 17 utilities and `uv` to provision a loopback database on port 55432. Database files, original uploads, and caches live under `.local`. The virtual environment lives under `.venv`.

```powershell
.\infrastructure\Start-LocalPostgres.ps1
.\infrastructure\Set-LocalEnvironment.ps1
uv sync --locked --managed-python --python 3.12
uv run --locked alembic upgrade head
uv run --locked uvicorn specsync.main:app --host 127.0.0.1 --port 8000 --no-access-log
```

Run the worker in a second PowerShell session from the same directory.

```powershell
.\infrastructure\Set-LocalEnvironment.ps1
uv run --locked python -m specsync.worker
```

### SpecSync frontend

Run the frontend in a third PowerShell session after starting the API and worker. Use Node.js 24 and the checked-in npm lockfile.

```powershell
. .\infrastructure\Set-LocalEnvironment.ps1
$env:NPM_CONFIG_CACHE = Join-Path (Get-Location) '.local\npm-cache'
Set-Location frontend
npm ci
npm run dev
```

Open the [SpecSync workspace](http://127.0.0.1:5173) or the [API reference](http://127.0.0.1:8000/docs). The development server proxies `/api/v1` to `127.0.0.1:8000`. Set `SPECSYNC_API_ORIGIN` before starting Vite when the API uses a different port. Run `npm run typecheck` and `npm run build` from `frontend` to verify the frontend bundle.

Start a product task at the top of the home page or AI workspace by attaching one supplier file and entering an instruction. One request saves the original and queues its import and review task. Open the task's batch review when results are ready, then use the existing approval and publication workflow. Use Advanced workflows for saved imports, catalog queries and edits, sourcing, or diagnosis.

An operator provisions the company and membership, then sets a Web password through a hidden terminal prompt. Use the resulting company UUID and the provisioned username at sign-in.

```powershell
$company = uv run --locked python -m specsync.bootstrap company 'Apparel Studio'
uv run --locked python -m specsync.bootstrap member $company employee 'Catalog employee' employee
uv run --locked python -m specsync.bootstrap password employee
```

Follow the [isolated Excel demo](docs/web-sprint2.md#isolated-excel-demo) to exercise both employee and owner roles using synthetic data.

Use the [M2 local supplier pilot](docs/m2-pilot.md) to evaluate approved supplier samples on loopback. It opens as one configured local workspace owner. Use the standard signed-in workspace with individual memberships to test employee and reviewer permissions.

The [agent runtime guide](docs/agent-runtime.md) covers task submission, baseline selection, and provider configuration.

The [Communications pilot](docs/development-operations.md#communications-pilot) runs customer inquiries through the sourcing workflow. The local Windows pilot supports [read-only Gmail trial authorization](docs/development-operations.md#connect-a-gmail-test-mailbox), tracks replies to labeled inquiries, and checks the company catalog before [Agent web search](docs/development-operations.md#run-agent-web-search). Reply drafts stay in Owner review.

| Setting | Purpose |
| --- | --- |
| `DATABASE_URL` | PostgreSQL URL using the `postgresql+psycopg` driver |
| `SPECSYNC_TEST_DATABASE_URL` | Dedicated PostgreSQL test database ending in `_test`. Tests reset its data. |
| `SPECSYNC_JWT_SECRET` | Private signing secret of at least 32 bytes |
| `SPECSYNC_STORAGE_DIR` | Shared API and worker directory for originals and staging |
| `SPECSYNC_POSTGRES_PASSWORD`, `SPECSYNC_POSTGRES_ADMIN_PASSWORD` | Separate Compose application and cluster initialization credentials |

The environment script reads locally generated credentials under `.local`, which Git ignores. Treat access to the database bootstrap commands and signing secret as an operator privilege.

### Docker Compose

With a running Docker Engine, load the environment and run `docker compose up --build`. Compose starts PostgreSQL, applies Alembic migrations, and starts the API and worker. The API binds to loopback on port 8000. Originals use the project bind mount at `.local/docker/objects`. PostgreSQL uses a Docker-managed Linux volume. On Windows, Docker Desktop manages the disk image that contains the volume, images, and build layers.

Startup, health checks, and backup and restore commands are in [development operations](docs/development-operations.md).

## Try the review workflow

Use an additional PowerShell session with the development environment loaded and an authorized local CSV or XLSX workbook. For a canonical import, use a `name` column and optional `description`, `supplier_code`, `color_label`, and `material` columns. The employee and owner tokens expire after 30 minutes.

```powershell
.\infrastructure\Set-LocalEnvironment.ps1
$suffix = [guid]::NewGuid().ToString('N')
$company = uv run --locked python -m specsync.bootstrap company "SpecSync Demo"
$null = uv run --locked python -m specsync.bootstrap member $company "owner-$suffix" "Demo Owner" owner
$null = uv run --locked python -m specsync.bootstrap member $company "employee-$suffix" "Demo Employee" employee
$owner = uv run --locked python -m specsync.bootstrap token $company "owner-$suffix"
$employee = uv run --locked python -m specsync.bootstrap token $company "employee-$suffix"
$api = 'http://127.0.0.1:8000/api/v1'
function Read-Headers($Token) { @{ Authorization = "Bearer $Token" } }
function Write-Headers($Token) {
    @{ Authorization = "Bearer $Token"; 'Idempotency-Key' = [guid]::NewGuid().ToString() }
}
$supplier = Invoke-RestMethod "$api/suppliers" -Method Post -Headers (Write-Headers $employee) `
    -ContentType 'application/json' -Body '{"display_name":"Demo Mill"}'
$supplierFile = Get-Item -LiteralPath (Read-Host 'Path to a local CSV or XLSX workbook')
$job = Invoke-RestMethod "$api/imports" -Method Post -Headers (Write-Headers $employee) `
    -Form @{ supplier_id = $supplier.supplier_id; file = $supplierFile }
Invoke-RestMethod "$api/imports/$($job.job_id)" -Headers (Read-Headers $employee)
```

After the worker reports `ready_for_review`, inspect the batch and its source evidence. This example publishes one chosen draft. Repeat the proposal, approval, and publication for each additional draft you want to publish.

```powershell
$batch = Invoke-RestMethod "$api/imports/$($job.job_id)/review" -Headers (Read-Headers $owner)
$draft = $batch.drafts[0]
$draft.claims | Format-List attribute_path, proposed_value, raw_text, locator
$operations = @($draft.claims | ForEach-Object {
    @{ field_path = $_.attribute_path; new_value = $_.proposed_value; source_claim_ids = @($_.claim_id) }
})
$proposal = @{ change_kind = 'create_product'; draft_id = $draft.draft_id; operations = $operations }
$change = Invoke-RestMethod "$api/changesets" -Method Post -Headers (Write-Headers $employee) `
    -ContentType 'application/json' -Body ($proposal | ConvertTo-Json -Depth 10)
Invoke-RestMethod "$api/changesets/$($change.change_set_id)/approve" -Method Post -Headers (Write-Headers $owner)
$result = Invoke-RestMethod "$api/changesets/$($change.change_set_id)/publish" -Method Post -Headers (Write-Headers $owner)
Invoke-RestMethod "$api/products/$($result.product_id)" -Headers (Read-Headers $employee)
Invoke-RestMethod "$api/products/$($result.product_id)/versions" -Headers (Read-Headers $employee)
```

For a reviewed amendment, use `change_kind` set to `update_product` and supply `product_id` and `expected_product_revision`. A variant update also supplies `variant_id` and `expected_variant_revision`. A stale revision receives 409. Preserve the original idempotency key when retrying the same write.

### Reject and close a batch

A manager with the current category grants or a company owner can reject a proposed or approved change set. This leaves its source draft available for a corrected proposal. An owner can reject an import draft itself when the row should be excluded from the batch. Both rejection endpoints require a JSON body such as `{"reason":"Duplicate source row"}` and an idempotency key. Rejection of a draft prevents publication of its linked proposals. Source files, claims, and reviewer audit records remain available.

The last draft decision closes the batch automatically. An owner can explicitly complete a batch with only terminal processing exceptions using `POST /imports/{job_id}/complete`. A batch with active import items or pending draft decisions returns 409. The completion response includes separate counts for approved and rejected drafts and final processing exceptions.

Run `uv run --locked python -m specsync.bootstrap --help` for company, member, category, and grant administration.

| Capability | Routes under `/api/v1` |
| --- | --- |
| Session and dashboard | `POST /auth/login`, `GET /me`, `GET /dashboard` |
| Suppliers | `GET /suppliers`, `POST /suppliers`, `GET /suppliers/{supplier_id}` |
| Imports | `POST /imports`, `GET /imports`, `GET /imports/{job_id}`, `POST /imports/{job_id}/retry` |
| Batch review | `GET /imports/{job_id}/review`, `GET /imports/{job_id}/review/summary`, `GET /imports/{job_id}/drafts/{draft_id}`, `GET /imports/{job_id}/drafts/{draft_id}/candidates` |
| Import disposition | `POST /imports/{job_id}/drafts/{draft_id}/reject`, `POST /imports/{job_id}/complete` |
| Originals and evidence | `GET /source-files/{file_id}/download` returns a short-lived URL for the same bearer identity. `GET /source-files/{file_id}/tabular-excerpt` opens a bounded worksheet or CSV excerpt. `GET /source-files/{file_id}/images` lists accessible embedded XLSX images. |
| Review and publication | `GET /changesets`, `POST /changesets`, `GET /changesets/{change_set_id}`, `POST /changesets/{change_set_id}/approve`, `POST /changesets/{change_set_id}/reject`, `POST /changesets/{change_set_id}/publish` |
| Catalog, history, and provenance | `GET /categories`, `GET /products`, `GET /products/{product_id}`, `GET /products/{product_id}/versions`, `GET /products/{product_id}/sources` |
| Soft deletion and restoration | `DELETE /products/{product_id}`, `POST /products/{product_id}/restore` |
| AI workspace | `POST /agent/tasks`, `GET /agent/tasks`, `GET /agent/tasks/{task_id}`, `POST /agent/tasks/{task_id}/resume`, `/pause`, `/cancel` |

## Data and review boundaries

- The [v0.4 design pack](docs/design-v0.4/README.md) is preserved as the reference. Canonical UTF-8 CSV and large canonical XLSX use `name` (required), `description`, `supplier_code`, `color_label`, and `material`. Supplier XLSX and PDF imports also support the layout profiles in [document import](docs/document-import.md), alongside image OCR and advisory historical matching.
- The original and its digest are saved before the source record, job, and outbox event commit. The worker persists bounded checkpoints using leases, fencing tokens, and unique draft constraints. A worker crash preserves committed checkpoints. Batch review opens after discovery and every row reaches a terminal state.
- The v0.4 OpenAPI draft marks batch review M2 and the same design pack allows it in the first slice. M1 includes batch review and accepts optional `draft_id` on a change proposal for exact claim linkage and batch validation. A supplier code can match multiple products. Product updates require an explicit internal ID.
- Material claims preserve source text as `[{"composition_text": "..."}]` pending agreement on a normalized composition schema. Missing composition stays empty. The reviewer can inspect the original field and locator before approving.
- Owners have company-wide publication authority. Managers need current grants for all affected categories, including both categories on a move. Uncategorized publication requires an owner. Publication rechecks both the publisher and the original approver.
- Soft deletion and restoration append new revisions. The 90-day restore window uses UTC and the deletion timestamp. Original file retention is independent and has no automatic expiry in this slice.
- The shared filesystem store supports single-node operation. The API bounds streamed multipart requests and uses a shared file-type byte budget for upload and parsing. Production object storage, edge request limits and identity-provider integration remain follow-up work.

The orphan report lists aged objects without a committed database reference. Pruning applies a 24-hour hold and skips in-flight and database-linked objects.

```powershell
uv run --locked python -m specsync.worker --report-orphans
uv run --locked python -m specsync.worker --prune-orphans
uv run --locked python -m specsync.worker --retry-job JOB_UUID --company-id COMPANY_UUID
```

## Verify

```powershell
. .\infrastructure\Set-LocalEnvironment.ps1 -Database specsync_test
$env:SPECSYNC_VISION_PROVIDER = 'disabled'
uv run --locked alembic upgrade head
uv run --locked alembic current
uv run --locked alembic check
uv run --locked ruff check backend tests infrastructure benchmarks
uv run --locked ruff format --check backend tests infrastructure benchmarks
uv run --locked pytest
Set-Location frontend
npm ci
npm run build
```

Integration tests reset only the dedicated PostgreSQL database named in `SPECSYNC_TEST_DATABASE_URL`; its name must end in `_test`. The GitHub Actions workflow runs backend checks against PostgreSQL 17. See the [performance benchmark](benchmarks/README.md) and [Web verification guide](docs/web-sprint2.md) for browser verification and reproduction steps.

| Directory | Contents |
| --- | --- |
| `backend/specsync` | API, authentication, catalog, review, storage, and worker |
| `backend/alembic` | PostgreSQL migrations |
| `frontend` | React workspace, TypeScript API client and browser verification |
| `infrastructure` | Native Windows development setup and Docker initialization |
| `benchmarks` | Loopback catalog, workbook, and agent orchestration evaluation |
| `tests` | API, worker, and database integration tests |
| `docs/design-v0.4` | Original design pack |
