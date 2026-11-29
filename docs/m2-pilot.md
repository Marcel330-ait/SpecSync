# M2 local supplier pilot

The pilot uses an isolated PostgreSQL database and original-file store. The browser opens as one configured local workspace owner so the operator can import and manually approve a proposal. The API issues a scoped session only through the configured loopback origin. Standard frontend mode and standard deployments use the existing sign-in flow.

## Start the workspace

Run the following in PowerShell 7 from the SpecSync root. The existing PostgreSQL setup script checks or starts the project cluster. Initialization creates the pilot database and its owner on the first run and reuses them on later runs.

```powershell
.\infrastructure\Set-M2PilotEnvironment.ps1 -Initialize
uv run --locked uvicorn specsync.main:app --host 127.0.0.1 --port 18083 --no-proxy-headers --no-access-log
```

Run the worker in a second terminal from the repository root. The profile uses Tesseract with English and Simplified Chinese. By default it looks in a WSL distribution named `SpecSync-Docker`. To use another installation, set `SPECSYNC_TESSERACT_COMMAND_JSON` after loading the profile.

```powershell
.\infrastructure\Set-M2PilotEnvironment.ps1
uv run --locked python -m specsync.worker
```

Run the frontend in a third terminal. `npm ci` is needed on first setup or after a lockfile change.

```powershell
.\infrastructure\Set-M2PilotEnvironment.ps1
Set-Location frontend
npm ci
npm run dev:local -- --port 5173
```

Open [the local pilot](http://127.0.0.1:5173). Use the same `127.0.0.1` address and port configured at startup. The browser connects to the isolated `SpecSync M2 Pilot` workspace. Keep this shared operator profile on the local machine.

## Prepare authorized inputs and a reference sheet

1. Place approved copies under `.local/m2-pilot/authorized`. Mask names, contact details, account identifiers and commercially sensitive text that is outside the assessment. Preserve layout, cell boundaries, image regions and the handwriting to be measured, or use an approved crop if that is the only part needed.
2. Use distinct case IDs for image-only tables, mixed selectable-text and image PDF pages, and photographed handwritten codes. A second person can transcribe the expected cells before the run. Record the expected candidate references only when approved history is available. Use the [apparel evaluation manifest format](apparel-evaluation.md#evaluate-an-authorized-local-sample) to record the required fields and relative paths for your samples.
3. In the spreadsheet or JSON reference, omit a field you are excluding from the score. Use `null` when it should stay unknown. Use `review: true` when the source should trigger an explicit review issue. Keep a known literal text value in `fields` when you want to measure whether the draft imported it or preserved it only for review.

Keep source files and the populated manifest within the local pilot directory. The runner processes the original with local Tesseract and stores the report and retained originals under `.local/m2-pilot/evaluations`. The separate evaluation database starts a fresh company per run.

## Run and review

In the Web workspace, create or select the pilot supplier, upload the files, and wait for the worker to finish. Open batch review and use each evidence card to compare the cited field against the original. Leave ambiguous values out of the proposal until there is exact evidence. For composition, confirm only a literal source claim. The normal approval and publish actions remain separate steps.

Run a reproducible synthetic check from the repository root with PostgreSQL running.

```powershell
.\infrastructure\Invoke-M2Evaluation.ps1
```

When approved files and verified expectations are available, use the populated manifest and the folder containing the source files.

```powershell
.\infrastructure\Invoke-M2Evaluation.ps1 `
    -Manifest .local\m2-pilot\authorized\manifest.json `
    -SourceRoot .local\m2-pilot\authorized
```

`results.json` reports draft and exception counts, exact and missing fields, expected values kept only for manual review, matching errors, review flags and source integrity checks. Record field mistakes separately from values deliberately withheld for human review. See the [evaluation method](apparel-evaluation.md) and [document parser scope](document-import.md).

## Synthetic verification

The four targeted synthetic originals produced all six expected drafts through the API, actual worker, local Tesseract and an isolated PostgreSQL database. The ruled PDF and standalone JPEG each produced two drafts, with all ten known values per file retained for manual confirmation. The mixed PDF entered two selectable-text fields and retained three image-derived fields for review. The simulated handwritten supplier code was retained for review, and the two other known fields entered the draft. The run counted four exact fields in draft payloads and twenty-four exact review-only fields. All four originals matched their uploaded bytes.

The standard nine-file synthetic regression generated 11 drafts and returned the five expected catalog candidates. The evaluation runner follows evidence pagination, including drafts with more than 25 claims. In the real 798 MB XLSX pilot workbook, a separate comparison against the saved worksheet text verified all 185 source SKU observations and 758 size values, with SHA-256 unchanged. Chrome showed the exact cited lines inside a multiline source cell. Extraction accuracy and review workload for actual complex supplier scans, mixed PDFs and handwriting still depend on annotated approved samples. Live model extraction and agent integration are deferred.
