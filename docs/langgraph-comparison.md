# LangGraph and the baseline dispatcher

## Reproduce the comparison

Run from the repository root on an isolated local PostgreSQL instance. The benchmark requires a fresh database named `specsync_benchmark` or `specsync_benchmark_*`. The role must match the database name and have no cluster privileges. The Windows provisioning helper verifies the SpecSync PostgreSQL cluster before creating the database. Use a unique database and output label for each run.

```powershell
. .\benchmarks\Use-NativeBenchmark.ps1 -Database specsync_benchmark_langgraph_demo
uv run --locked python benchmarks/langgraph_comparison.py --label langgraph-demo --runs 5 --port 18086 --timeout 45
```

The runner applies Alembic migrations, generates a fresh JWT secret, and starts a loopback API and a dedicated worker. It seeds synthetic tenants, sends signed requests through FastAPI, polls task status, and verifies official business output through read APIs. It stops its own child processes when finished. Output is written to `.local/benchmarks/<label>/result.json` with sanitized execution traces and a per-case failure field. The database is kept for inspection. Use `--workflow catalog_edit` or `--workflow sourcing` to run one profile.

## Measure a configured model

The default benchmark always uses the deterministic Fake provider. To test a configured HTTP model, load the agent provider environment for the target region and opt in with `--configured-model --workflow catalog_edit`. See the [provider settings](agent-runtime.md#model-settings-and-regional-deployment).

```powershell
. .\benchmarks\Use-NativeBenchmark.ps1 -Database specsync_benchmark_langgraph_model
uv run --locked python benchmarks/langgraph_comparison.py --label langgraph-model --workflow catalog_edit --configured-model --runs 1 --port 18086 --timeout 45
```

The configured endpoint receives a synthetic rename request. The runner verifies and publishes the edit in a fresh benchmark database. The configured-model profile measures each run from first use, with zero warm-ups. Service retries may incur additional model calls. Choose a fresh database and output label for each regional or model configuration.

The output records adapter mode and model identifiers from execution traces. Successful workflow timings measure verified publication. Model-call latency and usage include the available trace from failed attempts. `usage_reported_calls` counts traces with complete usage figures, and `usage_unknown_calls` accounts for missing figures and budget reservations that lack a persisted trace. Token totals use provider-reported counts. The cost is computed using the configured input and output prices.

## Product management scenario

Each engine receives the same explicit natural-language rename for a verified supplier code that matches two black cotton variants. A script acts as the employee and selects exactly one variant. It verifies that the result is a single proposed ChangeSet and that the product has no premature edit. The employee's approval attempt must be rejected. A separate owner approves and publishes through the regular review API. The script resumes the task, checks the resulting selected and adjacent variants, and verifies one additional product revision and one history entry for the ChangeSet.

With the Fake provider, one warm-up per engine is excluded. The measured cases alternate engine order, use fresh fixtures, run serially, and share a single API and worker. End-to-end latency begins immediately before task creation and ends after the catalog and version reads. Human actions are scripted. Latency includes the worker's one-second idle polling interval and the client's status polling. Worker elapsed time sums timestamps of completed execution records. It can include waits within attempts and excludes the time between attempts. P95 is a nearest-rank statistic from a small sample.

Local fixture execution uses zero reported input and output tokens and zero provider cost. The historical measurements below used the Fake provider and mock channels.

## Product management measurements

The `langgraph-final2` run used Python 3.12.14 on Windows, LangGraph 1.2.22, and PostgreSQL 17.11 with `fsync` and `synchronous_commit` enabled at Alembic revision `0010_langgraph_schema`.

| Metric | Baseline | LangGraph |
| --- | ---: | ---: |
| Verified workflows | 5 / 5 (100%) | 5 / 5 (100%) |
| End-to-end median | 3,348 ms | 4,590 ms |
| End-to-end P95 | 3,391 ms | 4,894 ms |
| Median summed worker execution time | 135 ms | 1,531 ms |
| Model calls across 5 workflows | 5 | 5 |
| Tool calls across 5 workflows | 15 | 15 |
| Input / output tokens across 5 workflows | 0 / 0 | 0 / 0 |
| Reported provider charge | USD 0 | USD 0 |

The median workflow took 1.24 seconds longer under LangGraph in this loopback run. The trace shows the Orchestrator handing off to Catalog, a persisted target-selection interrupt, Change preparing the selected rename, and a second interrupt until the approval path observes the published ChangeSet.

## Multi-supplier sourcing scenario

The paired run sends each engine the same incoming request to source 200 units. Each receives one opted-in mock supplier and the same unverified mock quote. The baseline uses its existing manual resume after reply, while the stored reply wakes the LangGraph task. The employee is denied approval. The owner approves the customer reply, and the runner verifies exactly one inquiry per supplier and one final customer reply even after repeated approval. It verifies that the generated customer reply omits the unverified quote.

End-to-end latency runs from task submission through the last message and quote verification. Channel and customer setup occur before timing. A separate LangGraph-only case uses three suppliers. One replies, one reaches an actual 12-second deadline, and one has no consent. It uses the same communications check and verifies the three supplier outcomes in the combined review result. This case exercises dynamic fan-out and partial fan-in.

## Sourcing measurements

The `langgraph-finalb` run used the same host, toolchain and PostgreSQL settings as the product management run. Results below compare the single-supplier cases.

| Metric | Baseline | LangGraph |
| --- | ---: | ---: |
| Verified workflows | 5 / 5 (100%) | 5 / 5 (100%) |
| End-to-end median | 2,228 ms | 3,521 ms |
| End-to-end P95 | 2,290 ms | 3,694 ms |
| Median summed worker execution time | 191 ms | 1,566 ms |
| Model calls across 5 workflows | 0 | 0 |
| Tool calls across 5 workflows | 25 | 45 |
| Input / output tokens across 5 workflows | 0 / 0 | 0 / 0 |
| Reported provider charge | USD 0 | USD 0 |

The three-supplier case completed in **15.489 seconds**, including the 12-second expiry period. The result contained one `replied`, one `timed_out`, and one `not_authorized` supplier. Each of the three graph rounds recorded three `supplier` nodes followed by `aggregate`. The run checked the customer review summary, the two authorized inquiries, and one owner-approved customer send. It recorded 18 tool calls and zero model calls.

## Engineering comparison

| Dimension | Baseline | LangGraph |
| --- | --- | --- |
| Workflow definition | Existing fixed steps and explicit task-row transitions | Typed state, named nodes, conditional edges and dynamic supplier branches |
| User interaction | Existing `resume` API drives stored step and task payload | Existing API records a resume generation that the worker uses with `Command(resume=...)` for the pending interrupt |
| Durability | Worker task and result persistence | Task and business persistence plus per-thread PostgreSQL graph checkpoints |
| Business effects | Existing authorized tools and fenced transactions | Same tools and fences, with business writes reconciled after graph planning |
| Trace | Worker step, tool and model events | Same event types plus role-tagged graph nodes and interrupt events |
| Cost drivers | Worker, PostgreSQL and configured model | Same business components plus graph runtime, checkpoint connection and synchronous checkpoint I/O |

The baseline remains available through `execution_engine: "baseline"`. A deployment can use it for the previously supported scenarios. Backward-compatible tasks retain the engine selected when submitted. The architectural decision and transaction boundaries are described in the [ADR](adr/0001-langgraph-agent-orchestration.md) and [workflow diagrams](langgraph-agent-graph.md).

## Recovery and authorization checks

The focused pytest suites use the repository's dedicated PostgreSQL test database. They inject a failure between the durable graph checkpoint and the business commit, exercise replay, verify permission revocation and cancellation, and drive a sourcing fan-out through reply, expiry, and failure. See the repository's test database setup before running these cases. [Test environment](../README.md#verify)

```powershell
uv run --locked pytest tests/test_langgraph_product.py tests/test_langgraph_sourcing.py tests/test_langgraph_runtime.py
```
