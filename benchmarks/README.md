# SpecSync M1 performance benchmark

## Large media-bearing XLSX verification

Generate the synthetic workbook under the local F-drive storage root. The fixture includes 20,010 ordinary catalog rows, two rows sharing a merged composition cell on a second worksheet, and independently generated JPEG assets with worksheet anchors and expected SHA-256 digests.

```powershell
. .\infrastructure\Set-LocalEnvironment.ps1
uv run --locked python benchmarks/build_large_xlsx.py --output .local/large-xlsx-pilot/fixtures
```

Run the [large workbook browser verifier](../frontend/tests/large_xlsx_pilot.py) against an isolated loopback pilot workspace. Its `--upload` mode uploads the actual XLSX in Chrome with the worker stopped and streams the saved original back for an exact hash check. Start the worker and run its `--verify` mode with the saved receipt. It checks the batch count and cursor, the last catalog source cell, all image anchors and byte hashes, a rendered gallery image and the original checksum.

The measured workbook was 65,513,478 bytes. The live browser uploaded one original in 1.534 seconds on loopback. The saved task reached review with 20,012 drafts across 201 successful worker chunks. Both merged composition records stayed in manual review. The gallery listed all 39 image anchors, and the last catalog code was visible from row 20,011. These measurements cover the generated fixture on the local host.

To reproduce the test above 1,000 MB, generate a workbook with JPEG parts stored without additional ZIP compression and run the same browser verifier with its manifest.

```powershell
uv run --locked python benchmarks/build_large_xlsx.py --output .local/one-gib-xlsx/fixtures --rows 5010 --target-mib 976 --stored-media
```

The generated workbook was 1,024,864,220 bytes. Chrome received a successful upload in 20.961 seconds on loopback. The original matched its size and SHA-256 before and after processing. A separate worker processed 51 chunks and produced 5,012 drafts, including two with merged composition requiring review. All 171 images matched the expected worksheet anchors and SHA-256 digests. Chrome rendered the gallery, and the source excerpt returned the last catalog code from row 5,011. These measurements describe the synthetic fixture on one local host.

The harness exercises a real Uvicorn API over loopback TCP against a dedicated PostgreSQL database. It starts and stops its own API and worker processes. Generated workbooks, source originals, logs, metrics, and individual HTTP timings live under `.local/benchmarks`. PostgreSQL data stays in the configured benchmark cluster.

## Clean run

Install the project's development dependencies and start the native SpecSync PostgreSQL cluster. From the repository root in PowerShell 7, provision a fresh non-admin database per profile. Give each run a new database name and output label. Provide the path to `psql.exe` if it is absent from PATH.

```powershell
. .\benchmarks\Use-NativeBenchmark.ps1 -Database specsync_benchmark_repro_query
$env:PYTHONPATH = (Resolve-Path .\backend).Path
& .\.venv\Scripts\python.exe .\benchmarks\run.py query --label repro-query --revision-label '<git revision>' --users 50 --requests-per-user 100 --rows 100000 --port 8012

. .\benchmarks\Use-NativeBenchmark.ps1 -Database specsync_benchmark_repro_import
& .\.venv\Scripts\python.exe .\benchmarks\run.py import --label repro-import --revision-label '<git revision>' --rows 100000 --workers 4 --timeout 300 --workbook .local/benchmarks/catalog-100k.xlsx --port 8013

. .\benchmarks\Use-NativeBenchmark.ps1 -Database specsync_benchmark_repro_mixed
uv run --locked python .\benchmarks\run.py mixed --label repro-mixed --revision-label '<git revision>' --users 50 --rows 100000 --workers 4 --timeout 300 --workbook .local/benchmarks/catalog-100k.xlsx --port 8014
```

Use `--source-root` for a separate checkout or Git archive. Set `PYTHONPATH` to that source's `backend` before calling the harness. The import profile reuses the exact workbook bytes when the supplied path exists. Port values must be free. A process exit code of `2` means the profile missed its target and wrote `result.json`. Use the result file together with the API and worker logs when inspecting failures.

The harness guards against accidentally migrating a regular development database. It requires `specsync_benchmark` or `specsync_benchmark_*`, a matching role without cluster administration privileges, and an empty catalog. The PowerShell helper uses the existing local admin credential solely to create the designated role and database in the SpecSync cluster. It leaves only the non-admin connection URL in the process environment for the benchmark.

## Workloads

- **Exact catalog query.** A synthetic company contains 100,000 products, 100,000 variants and 100,000 verified supplier identifiers distributed across 10 suppliers. Fifty separate authenticated employees each use an independent persistent HTTP connection. They issue 5 warm-up lookups each before the timed run starts, then each issue 100 closed-loop requests with one outstanding request per user. The route is `GET /api/v1/products?supplier_id=…&supplier_code=…`. Lookup keys are sampled uniformly with a deterministic random sequence. Every response is checked for HTTP 200 and the single expected product UUID. The elapsed HTTP time includes reading the complete response body. P95 is the nearest-rank percentile of successful requests, with errors counted separately. The run must have zero errors to meet the target.
- **Structured Excel import.** One sheet contains 100,000 data rows with five text columns `name`, `description`, `supplier_code`, `color_label` and `material`. Four independent worker processes consume the live PostgreSQL outbox and process items. The clock starts before the multipart upload and ends when the HTTP status route first reports `ready_for_review`. This includes durable upload, outbox pickup, row discovery and draft, evidence and claim commits. Workbook creation is outside the clock. The status route is polled roughly once a second. A successful run checks that all 100,000 rows succeeded with no active or failed items and verifies 100,000 drafts, 500,000 evidence rows and 500,000 claims directly in PostgreSQL.
- **Mixed team workload.** Fifty authenticated employees keep looking up exact supplier codes while four workers process the same 100,000-row workbook. An employee and an owner in a second synthetic company share the same API and database. They submit, approve and publish a product edit during the import. The check verifies employee approval denial, rejection of premature publication, and read-back of the single new product version. The report gives exact lookup P95 for requests that start and finish while the job is observed running, separately from P95 for all measured requests. It also records the review timing and validates that the review overlapped the running import.

The standalone query profile covers supplier-scoped exact search with an already populated catalog and warmed connections. Both workbook profiles cover deterministic literal-text extraction from a well-formed workbook. Name fragment search, public-network latency, soak behavior, multiple simultaneous workbooks, production capacity, formula calculation, AI inference, large-batch review retrieval, and human response time are outside these profiles.

## Measured host

Windows 11 build 26200, Intel Core Ultra 9 185H with 16 physical cores and 22 logical processors, 31.4 GiB RAM, and a Crucial CT2000P3PSSD8 NVMe device hosting the NTFS F: volume. Native PostgreSQL 17.11 ran on the same machine with `fsync=on`, `synchronous_commit=on` and `max_connections=100`. The harness used Python 3.12.14 with one API process. The workbook was 2,506,805 bytes, SHA-256 `b318603e7456168f2595fee381cd549b66844a18efaeb83267385fa0269c09b3`.

## Results

| Source | Profile | Result |
|---|---|---|
| `94580e8`, Alembic `0002_workflow_guards` | Exact catalog lookup | 50 peak requests in flight, 5,000 correct responses, zero errors, p95 **1,116.20 ms**. |
| `94580e8`, Alembic `0002_workflow_guards` | 100,000-row XLSX with four workers | **Incomplete at the five-minute cutoff**. The HTTP status reported 7,187 succeeded, zero failed, and 92,813 active at 300.143 s. |
| 0004 checkpoint candidate, Alembic `0004_worker_lookup` | Exact catalog lookup | 50 peak requests in flight, 5,000 correct responses, zero errors, p95 **915.42 ms**. |
| 0004 checkpoint candidate, Alembic `0004_worker_lookup` | 100,000-row XLSX with four workers | **191.386 s to `ready_for_review`**. All 100,000 rows succeeded with zero failed or active items. |

The baseline lookup took 60.632 s at 82.46 successful requests per second. The median was 542.77 ms, p99 was 1,369.20 ms, and the maximum was 1,670.98 ms. The seeded database occupied 123,279,027 bytes.

The baseline import upload returned HTTP 202 at 0.375 s. Discovery became visible at 62.371 s. The database occupied 201,717,427 bytes during the cutoff snapshot. PostgreSQL `EXPLAIN` showed a sequential scan of `import_items` below the chunk filter, sort, and row lock for single-item processing. The harness stopped its four workers and API after the timed cutoff. The isolated baseline job retains its committed progress.

The candidate lookup took 49.433 s at 101.15 successful requests per second. The median was 420.65 ms, p99 was 1,292.27 ms, and the maximum was 1,895.62 ms. The seeded database occupied 123,074,227 bytes.

The candidate import returned HTTP 202 at 0.536 s, and discovery became visible at 59.844 s. PostgreSQL contained 100,000 drafts, 500,000 source-evidence records and 500,000 claims. The database occupied 665,368,243 bytes after the worker processes stopped.

The worker used an index keyed by company, job, chunk and item status. PostgreSQL `EXPLAIN` confirmed an index scan for the checkpoint lookup. The worker commits up to 25 items per checkpoint and checks full-job item counts once all chunks have terminated. Its frozen `worker.py` had SHA-256 `b4384e0367ec8cbbea58b7f10c575a2dcea4d7795d0c2b3fe7cc870700cdad2b`.

Local result files are `.local/benchmarks/baseline-import/result.json`, `.local/benchmarks/baseline-query/result.json`, `.local/benchmarks/candidate-import/result.json`, and `.local/benchmarks/candidate-query/result.json`.

The complex-import release on Alembic `0005_review_decisions` also ran the same canonical five-column workbook through the large-workbook streaming path. All 100,000 rows reached `ready_for_review` in 99.253 s with four workers. The database verification counted 100,000 drafts and 500,000 records each for evidence and claims. This measures the canonical workbook on the local host. The raw run is in `.local/benchmarks/m2-complex-final/result.json`.

## Sprint 2 backend rerun

The frozen Sprint 2 backend used Alembic `0007_web_login` and native PostgreSQL 17.11 with `fsync=on` and `synchronous_commit=on`. The same Windows host and harness ran the profiles sequentially against separate fresh databases. The local backend snapshot is based on `8a8a175` with the Sprint 2 changes and has source-manifest SHA-256 `ee739814744034f85757d3b854423c481ea0a348b3fe56484b477255cd065438`.

| Profile | Result |
|---|---|
| Exact lookup across 100,000 products with 50 concurrent authenticated users | **596.78 ms p95**. All 5,000 measured requests returned the expected product, with zero errors. |
| 100,000-row structured XLSX with four independent workers | **98.007 s** from upload start to `ready_for_review`. All 100,000 rows succeeded with zero failed or active items. |

The lookup profile observed 50 requests in flight. Median latency was 270.77 ms, p99 was 693.21 ms and maximum was 916.95 ms. The measured run took 31.203 s at 160.24 successful requests per second. The seeded catalog occupied 123,360,947 database bytes.

The upload returned HTTP 202 after 0.184 s, and discovery was visible after 31.073 s. The test verified 100,000 stored drafts, 500,000 evidence records and 500,000 claims. The completed import occupied 745,223,859 database bytes. The input workbook matches the SHA-256 documented above.

Raw measurements are in `.local/benchmarks/web-sprint2-query/result.json`, `.local/benchmarks/web-sprint2-query/request-latencies-ms.json` and `.local/benchmarks/web-sprint2-import/result.json`. The harness issues bearer tokens before timing. Password verification, browser rendering, simultaneous query and import load, and large-batch review retrieval are outside these profiles. The 100,000-item review keyset regression runs separately in `tests/test_review_pagination.py`.

## Mixed team workload verification

On 2026-11-17 the working tree at Alembic `0010_langgraph_schema` ran the mixed profile with one Uvicorn process, four worker processes and a dedicated PostgreSQL 17.11 database on the measured Windows host. The run reused the canonical workbook and met both local timing targets.

| Operation | Measured result |
|---|---|
| Exact lookups while the import was observed running | 50 authenticated employees, 15,162 correct responses, zero errors, **455.68 ms P95** against the 2 s target. |
| Exact lookups across the measured run | Peak of 50 requests in flight, 25,445 correct responses, zero errors, 438.63 ms P95. |
| 100,000-row Excel upload and processing | HTTP 202 in 0.845 s. Reached `ready_for_review` in **130.949 s** against the 300 s target. All 100,000 rows succeeded. PostgreSQL confirmed 100,000 drafts, 500,000 evidence records and 500,000 claims. |
| Existing-product change review | The complete API sequence overlapped the running import and took 3.654 s, including authorization checks and read-back. Employee approval returned 403, premature publication returned 409, and owner publication added exactly revision 2. The approval and publication requests took 297.65 ms and 509.48 ms. |

The review used a separate synthetic company sharing the same API and database. The measured sequence excludes human decision time, browser rendering, WAN latency, cloud models and supplier files. See [run results](../.local/benchmarks/mixed-team-20261117203054/result.json) and [all measured successful lookup timings](../.local/benchmarks/mixed-team-20261117203054/request-latencies-ms.json).

## Agent orchestration

`langgraph_comparison.py` starts the real API and worker in an isolated synthetic PostgreSQL database. It compares the baseline and LangGraph engines on a reviewed variant rename and a single-supplier sourcing scenario, then verifies dynamic partial results across three suppliers with LangGraph. Use `--configured-model --workflow catalog_edit` to opt in to the configured HTTP model and measure it with synthetic data. See the [run commands, metrics and traces](../docs/langgraph-comparison.md).
