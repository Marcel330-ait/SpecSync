# Apparel extraction evaluation

The runner submits originals through the FastAPI import route, processes jobs with the production worker code, and retrieves the review, candidate, and original-download responses. It creates an isolated evaluation company and seeded reference catalog in a dedicated loopback PostgreSQL database. OCR uses local Tesseract. Each evaluation run keeps its own working directory and source objects.

## Reproduce the synthetic run

From the repository root in PowerShell, with the native SpecSync PostgreSQL cluster running:

```powershell
. .\infrastructure\Set-LocalEnvironment.ps1
. .\benchmarks\Use-NativeBenchmark.ps1 -Database specsync_benchmark_apparel_eval
$env:SPECSYNC_EVAL_DATABASE_URL = $env:SPECSYNC_BENCHMARK_DATABASE_URL
$env:SPECSYNC_TESSERACT_LANG = 'eng'
$run = Join-Path '.local\apparel-evaluation' (Get-Date -Format 'yyyyMMdd-HHmmss')
.\.venv\Scripts\python.exe benchmarks\apparel_eval.py --output $run
```

With Tesseract on PATH, the default provider finds it automatically. For the SpecSync WSL development installation, set the explicit local command before running the last line:

```powershell
$env:SPECSYNC_VISION_PROVIDER = 'tesseract'
$env:SPECSYNC_TESSERACT_COMMAND_JSON = '["wsl.exe","-d","SpecSync-Docker","--","tesseract"]'
```

The output contains the generated fixtures, ground-truth manifest, imported objects, and `results.json`. On another host, set `SPECSYNC_EVAL_DATABASE_URL` to a dedicated loopback database with a name ending in `_eval`, a matching owner role, and no cluster-level privileges. The runner applies the project migrations to that database.

## Measured run on November 15, 2026

PostgreSQL 17.11, local Tesseract 5.3.4 with the English model, nine synthetic originals. The run used the real API and database worker and took 2.57 seconds after database setup and fixture generation. The image fixtures are synthetic document photographs. The handwritten article number is simulated with drawn strokes.

| Case | Drafts | Exact known fields | Extra review flags |
|---|---:|---:|---:|
| Canonical Excel | 1 | 4/4 | 0 |
| Excel with merged title, headers, and data | 2 | 5/6 | 2 |
| Supplier PDF with ruled cells | 1 | 4/4 | 0 |
| Image-only scanned PDF | 1 | 4/4 | 0 |
| Photo containing multiple products | 2 | 8/8 | 0 |
| Photo with a simulated handwritten article number | 1 | 3/3 | 0 |
| Source with missing composition | 1 | 3/3 | 0 |
| Same supplier code, different fabrics | 1 | 4/4 | 1 |
| Repeated source with conflicting compositions | 1 | 2/2 | 1 |

- Extraction matched 37 of 38 known fields exactly (97.37%). One known field was absent from the draft payload (2.63%). The product name on a merged data row remained available as a review-only claim.
- All 11 expected drafts were generated. Four rows surfaced an explicit review issue, ambiguous match, or candidate conflict. The simulated handwritten code was read correctly and had no additional priority flag. All 11 drafts remain subject to the human publication gate.
- The system returned all five expected candidates and zero unexpected candidates. The same-code cases preserved both catalog alternatives. Four comparable differences were shown as candidate conflicts.
- All 40 claims contained raw source text and a locator. Four rows were checked for absent canonical composition and all four remained absent. The conflict case retained both literal material alternatives for review.
- All nine downloaded originals matched their uploaded bytes. Replaying with the same key returned the original job. Submitting the repeated source with a fresh key produced an independent job with the same draft values. The reference products, variants, and identifier mappings were unchanged.

Exactness compares the draft payload against each annotated nonnull field. The missing rate counts absent draft payload fields over the same denominator. Deliberately unsupplied or conflicted fields are checked separately. Candidate errors compare advisory targets with the expected reference set. The explicit review count includes parser issues, failed expected items, ambiguous matches, source conflicts, and differences reported against candidate catalog records.

These fixtures measure the listed layouts. Field accuracy on production supplier documents and real handwriting needs a separate authorized sample.

## Follow-up with OCR uncertainty review

The local Tesseract path now withholds product names, supplier codes, and literal material values when the lowest available word score overlapping the extracted value is below 0.90. When an OCR provider reports only a line score, the worker uses that score. Missing scores stay unknown. The original average line score remains available with the evidence.

The 0.90 cutoff is a provisional heuristic exercised on synthetic fixtures. Treat each value as an engine-specific OCR score and consult the original to verify the text. Each withheld value remains an exact review-only claim with its source text, position, and score. Candidate generation uses the remaining draft data. A reviewer can confirm the cited value or leave the field unknown. Material confirmation still requires exact source evidence.

On the same nine synthetic originals, explicit flags increased from four to five with all five expected flags observed. The simulated article code was transcribed exactly, but its lowest value word scored 0.8899. The average line score was 0.9244. The code stayed available for confirmation and was absent from the draft payload. Exact known fields in draft payloads changed from 37/38 to 36/38 (94.74%). Both omissions retained exact evidence for review.

The follow-up again generated 11 drafts. All 40 claims had source text and a locator, all five candidates matched the expected reference sets, four checked compositions remained absent, and all nine downloaded originals matched their uploaded bytes.

## Evaluate an authorized local sample

Create a manifest in the shape below and place the approved source files under an isolated local directory. Use stable sample IDs and masked reference records when possible.

```json
{
  "catalog": [
    {
      "ref": "example-reference",
      "name": "Example work shirt",
      "supplier_code": "AB-001",
      "color_label": "Navy",
      "material": "100% Cotton"
    }
  ],
  "cases": [
    {
      "id": "authorized-example-1",
      "file": "masked/supplier-catalog.xlsx",
      "repeat": false,
      "records": [
        {
          "sequence": 1,
          "item_locator": "sheet=\"Catalog\";row=4",
          "fields": {
            "name": "Example work shirt",
            "supplier_code": "AB-001",
            "color_label": "Navy",
            "material_details": "100% Cotton"
          },
          "candidates": ["example-reference"],
          "source_conflicts": [],
          "review": false
        }
      ]
    }
  ]
}
```

`item_locator` is optional and is preferred when the truth can be anchored to an exact row. Otherwise, use the independently annotated source record sequence. Set a field to null when the draft should leave it absent. Omit fields outside the assessment. `repeat: true` also checks response replay and independent re-import.

```powershell
.\.venv\Scripts\python.exe benchmarks\apparel_eval.py --output $run --manifest $manifestPath --source-root $authorizedInputDirectory
```

Choose a fresh output directory for each invocation. All processing stays within the loopback evaluation database, local API/worker, and local Tesseract. The manifest's source files are read in place, and their imported copies stay in the evaluation output directory. Treat the run directory and dedicated database according to the permitted handling of the sample. The report records declared case IDs, result categories, and counts.

