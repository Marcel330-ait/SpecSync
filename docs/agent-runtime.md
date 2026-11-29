# SpecSync Agent Runtime

The [SpecSync Agent Workshop](agent-workshop.md) streams authorized execution events and replays recorded work.

The existing FastAPI application and PostgreSQL-backed worker execute agent tasks. A task uses the current company membership of its requester. Each worker attempt commits its authorized domain effects and task status in one fenced transaction. LangGraph saves planning state and interrupts through a separate PostgreSQL connection. The worker reconciles that progress with official business state on retry. Tool and model budgets are reserved before the call. Existing import processing and reconciliation continue independently. [Workflow diagrams and transaction boundaries](langgraph-agent-graph.md)

## Roles and approved operations

| Role | Live operation | Authority |
| --- | --- | --- |
| Orchestrator | Routes typed graph state for natural-language product management and sourcing, and routes fixed steps for other tasks | Selects only a supported workflow |
| Document Intelligence | Reads the saved import and evidence. Optionally transcribes one selected PDF page or standalone image into a separate review batch | Original remains immutable. Model-derived claims require confirmation and never supply composition |
| Catalog Intelligence | Returns verified supplier-code and exact-name candidates, detects conflicts, and compares confirmed product and variant data | Returns candidates and evidence. An ambiguous edit waits for target selection |
| Change Management | Prepares a cited create proposal or a version-checked catalog edit, and reads change status | The existing review endpoints check current authority for approval and publishing |
| Sourcing | Searches the catalog, records Wish Pool candidates and combines replies, timeouts and consent or failure outcomes across suppliers | An employee can add candidates. Unverified stock and customer price are unknown |
| Communication | Records and deduplicates authorized mock messages, keeps an unambiguous literal quantity, correlates inquiries and drafts an English reply | Owner approval is required for the final mock customer send |
| Doctor | Inspects scoped agent failure metadata and requeues one eligible task, or records an escalation | Owner only. Aggregate budgets stay in effect. A fallback must be configured, verified and in the same declared region |

Tools use validated input and output schemas, registered role permissions and classified errors. Workflow mutations use task or message idempotency and the current actor. Traces record role-tagged graph nodes and interrupts, tool or model status, latency, and reported token and cost counters. Exported trace entries use an allowlist of operational metadata. Customer content is untrusted data. The model can return only the configured structured result and cannot execute a business tool directly.

## Run locally

Use an independent test database for evaluation. Apply Alembic `head` before running the new API and worker. Open **AI workspace** at `/ai` to inspect tasks.

```powershell
. .\infrastructure\Set-LocalEnvironment.ps1
uv run --locked alembic upgrade head
uv run --locked uvicorn specsync.main:app --host 127.0.0.1 --port 8000
```

In a second loaded environment run `uv run --locked python -m specsync.worker`. Run the frontend with `npm.cmd run dev` from `frontend`. The M2 loopback pilot opens as one configured owner for local testing. Use standard signed-in mode with an employee and owner to exercise production permission boundaries. Keep test fixtures and runtime artifacts under `.local` on the project drive. [M2 local pilot setup](m2-pilot.md)

Use **Start a task** from **Overview** or **AI workspace**. For a catalog lookup or a specific edit, leave the file field empty and select **Start catalog task**. This runs the existing LangGraph product workflow. To extract a supplier document, select **Add supplier file**, describe what to extract, and select **Start with file**. Adding a file creates an import task and sends the extracted fields to batch review.

Submit tasks to `POST /api/v1/agent/tasks` with an `Idempotency-Key`. Fetch list and detail from the same prefix. New `catalog_edit` and `sourcing` tasks default to `execution_engine: "langgraph"`. Set `execution_engine: "baseline"` on a new task to use the previous single-supplier or rename workflow. Existing tasks keep the engine selected at creation. `product_ingestion` and `diagnose` use the baseline.

Task controls use `POST /api/v1/agent/tasks/{task_id}/pause`, `/resume`, or `/cancel` with a new idempotency key per intended action. Reuse the same key when retrying the same action. Resume submits an optional `input` object to the current interaction and preserves the original request.

- **Product management (Workflow A).** Use the quick task composer, choose **Product search or edit** in the advanced form, or submit a `catalog_edit` task. The catalog workflow can find a product and propose edits to a product name, product description, variant display name, or variant color. To include Document evidence, select a saved import in AI workspace or set `input.import_job_id`. Select the intended match if the target is ambiguous. Unsupported edits stop in the workflow. API clients can resume with `input.product_id` and, for a variant edit, `input.variant_id`. Open Change review to check the exact field and value, then have an authorized reviewer approve and publish. Resume the agent task to record the publication outcome.
- **Multi-supplier sourcing (Workflow B).** Provision a mock connection as Owner and create a customer. Record a mock customer message with a `supplier_ids` list and optional `supplier_reply_timeout_seconds`. Submit `sourcing` with `input.message_id`. An opted-in supplier can receive one mock inquiry. A reply or due supplier deadline wakes the graph automatically. Review the partial outcomes and approve the generated customer reply as Owner. The baseline uses a single `supplier_id` and a manual task resume after the mock reply.
- **Product ingestion.** Use `product_ingestion` with `input.import_job_id`, or an existing `source_file_ids` reference. Upload through AI workspace or the existing import page. Use `model_assist: true` and `model_page` to request help reading a PDF page or image. Inspect the batch evidence. To prepare one create proposal, resume with the draft ID and selected `field_names`. Use Change review to approve and publish, then resume to read the change status.

From **Import details** or **Batch review**, open **Preview original** for a PDF or a JPEG/PNG. Navigate to the PDF page you want to check and select **Recheck page with AI**, or select **Recheck image with AI** for a photo. Confirm the selected page or image to send a bounded raster to the configured model. Open **AI review batch** from the completed task to inspect extracted claims with source evidence. Recheck preserves the original and the initial batch. Every derived field requires human review, and fabric composition must come from separately verified evidence. Document rechecks use the approved single-provider configuration. Catalog cross-region fallback applies to catalog text tasks.
- **Diagnostics.** Use `diagnose` with a `target_task_id`. An Owner may request `retry: true`. Eligible failures can be recovered once within the remaining budgets. The diagnostic result classifies the fault and shows recovery or escalation.

Open **Use an example request** in the catalog task form to fill in an example. Use the actual supplier code or product name and the new value when writing an edit request.

Put the new value in quotation marks to preserve punctuation at the end of the value. For example, use `Update the description of A6326 to "Lightweight field jacket."` to keep the period in the description.

| Operation | Example request |
| --- | --- |
| Find a product | `Find product A6326` |
| Change a product description | `Update the description of A6326 to Water-resistant field jacket.` |
| Change a product description in Chinese | `把 A6326 的商品描述改为轻量夹克。` |
| Change a specific variant color | `Change the color of the black cotton variant of A6326 to Navy.` |
| Change a variant color in Chinese | `把 A6326 的变体颜色改为藏青。` |

## Model settings and regional deployment

The default `SPECSYNC_AGENT_PROVIDER=fake` exercises natural-language control and scripted fixture responses without external requests. It returns no product fields for an unknown image. `disabled` allows the deterministic import and business steps without a model. Two optional adapters accept a Responses endpoint (`responses`) or a Chat Completions-compatible endpoint (`chat`). The latter uses a locally validated JSON result for image calls and can use a function result for text when `SPECSYNC_AGENT_TOOL_CALLING=1`.

For a configured model, set `SPECSYNC_AGENT_PROVIDER` to `chat` or `responses`. Provide the full model request URL in `SPECSYNC_AGENT_ENDPOINT`, the model ID in `SPECSYNC_AGENT_MODEL`, and the API key in the worker's secret environment. Set `SPECSYNC_AGENT_INPUT_USD_PER_MILLION` and `SPECSYNC_AGENT_OUTPUT_USD_PER_MILLION` for the model. SpecSync computes an estimated charge from reported token counts and these rates.

Use one profile per approved deployment region. For example, pair `chat` with an Alibaba Model Studio Chat Completions endpoint and that workspace's regional key, or pair `responses` with an eligible OpenAI Responses project. Verify the selected model's inference scope, processing location, and retention for each deployment. Set `SPECSYNC_AGENT_REGION` for that profile. A fallback uses the same settings with `SPECSYNC_AGENT_FALLBACK_`, plus `VERIFIED=1` and `REGION` matching the primary profile. [Alibaba Model Studio regional endpoints](https://www.alibabacloud.com/help/en/model-studio/base-url) · [OpenAI data residency](https://developers.openai.com/api/docs/guides/data-residency) · [Responses function calling](https://developers.openai.com/api/docs/guides/function-calling)

### Automatic model failover

The worker prefers its configured primary model while it is healthy. A timeout, network failure, rate limit, or upstream 5xx error triggers one attempt on the eligible alternate. The worker prefers the healthy provider during a 60-second cooldown. Each attempt uses its own model budget reservation and trace entry. Authentication errors and invalid output stay visible on the provider that returned them. If both attempts fail with transient errors, the worker applies its existing bounded retries. Proposed product changes still follow the same human review and publishing workflow.

| `SPECSYNC_AGENT_AUTO_FAILOVER` | Scope |
| --- | --- |
| `disabled` | Default. Uses the selected model for each task. |
| `same_region` | Automatic failover to a verified fallback in the declared primary region. |
| `catalog_cross_region` | Uses the cloud model pair for catalog text lookup and edit requests. The deployment explicitly allows those requests to reach both configured regions. Both regions must be declared and the fallback verified. |

To enable automatic failover between your Beijing and overseas profiles for eligible catalog requests, run this from the repository root in the PowerShell terminal that will start the worker. Paste each key at its hidden prompt. The process environment holds the keys and passes them to the worker it starts. To use a Beijing workspace endpoint, add `-MainlandEndpoint` with its full Chat Completions request URL. Choose `-PrimaryProfile OverseasOpenAI` to prefer OpenAI when it is healthy.

Add `-RememberKeys` when you want Windows to save both keys for this project. Subsequent runs of `Set-AgentNetworkFailover.ps1` read the saved keys under the same Windows account and load them for the worker. While that worker is running, failover uses the loaded keys directly. Windows encrypts the saved keys in `.local/agent-keys` using DPAPI. [Windows PowerShell encryption](https://learn.microsoft.com/en-us/powershell/module/microsoft.powershell.security/convertfrom-securestring?view=powershell-5.1)

```powershell
. .\infrastructure\Set-LocalEnvironment.ps1
.\infrastructure\Set-AgentNetworkFailover.ps1 -AllowCrossRegionCatalog
uv run --locked python -m specsync.worker
```

Load the intended database environment and restart its worker to apply the profile. Workers consuming the same queue can have different profiles, so apply the intended routing mode to each worker that should use it. For a deployment that keeps model processing in one region, use `same_region` with both endpoints in that region. Doctor's explicit recovery uses its same-region fallback. With `catalog_cross_region`, document import uses the existing extraction and review workflow. Use a separate approved model profile for optional document image inference.

To verify the pair on synthetic data, run regional acceptance with `-ExerciseFailover`. It loads both keys in hidden prompts and starts a dedicated worker with a fresh benchmark database. The worker receives an injected HTTP 503 at a loopback endpoint for the primary route. The configured alternate handles the lookup and description edit at its normal endpoint. The report records each attempt and verifies the edit is awaiting human approval. `-Profile` selects the route to fault. Use `-Endpoint` and `-FallbackEndpoint` to specify request URLs in that order if your projects use dedicated endpoints. The script restores its temporary environment after the run.

```powershell
& '.\infrastructure\Invoke-RegionalAgentAcceptance.ps1' -Profile MainlandAlibaba -ExerciseFailover
```

### Verify a regional model from PowerShell

To get a Beijing Model Studio key, sign in to the Beijing API Key console, create a key in the correct business workspace, and copy it when the console displays it. Complete the activation or account verification steps shown by the console. [Beijing API Key console](https://bailian.console.aliyun.com/cn-beijing/model/settings/api-key) · [Model Studio key instructions](https://help.aliyun.com/zh/model-studio/get-api-key)

To get an OpenAI key, choose an API project with model access and select **Create new secret key** in its API Keys page. Check API billing and available credit for the same organization. [OpenAI API Keys](https://platform.openai.com/api-keys) · [Project key instructions](https://help.openai.com/en/articles/9186755-managing-projects-in-the-api-platform) · [API Billing](https://platform.openai.com/settings/organization/billing/overview)

From the repository root, open PowerShell and run the matching command. The script uses that provider's `DASHSCOPE_API_KEY` or `OPENAI_API_KEY` when it is already set in the terminal. It can also load keys saved for the current Windows account. If neither is available, paste the new key at the hidden prompt and press Enter. Add `-RememberKeys` to save the keys used during acceptance. `Set-AgentModelProfile.ps1 -RememberKey` saves a single provider key when configuring a worker directly. The acceptance script restores its temporary environment when it finishes.

```powershell
& '.\infrastructure\Invoke-RegionalAgentAcceptance.ps1' -Profile MainlandAlibaba
& '.\infrastructure\Invoke-RegionalAgentAcceptance.ps1' -Profile OverseasOpenAI
```

The Beijing profile defaults to `qwen-plus-2025-04-28`. The OpenAI profile defaults to `gpt-5.4-mini` at the global project endpoint. For workspace-specific or regional projects, use the matching key and pass `-Endpoint`, `-Region`, and `-Model` for that deployment. Supply its rates with `-InputUsdPerMillion` and `-OutputUsdPerMillion` for the cost estimate. Verify inference location for the selected project and model. [Beijing endpoint and inference scopes](https://www.alibabacloud.com/help/en/model-studio/beijing-access-information) · [Qwen Plus model and prices](https://www.alibabacloud.com/help/en/model-studio/qwen-plus) · [OpenAI regional projects](https://developers.openai.com/api/docs/guides/data-residency) · [GPT-5.4 mini model and prices](https://developers.openai.com/api/docs/models/gpt-5.4-mini)

Each run submits a synthetic catalog lookup and description edit through the live model, API, and worker in an isolated database. The edit ends as a proposed ChangeSet for human review. Open the printed acceptance report for task outcomes, token counts, estimated costs, and verified approval checks. For a deployed worker, load `Set-AgentModelProfile.ps1` in its startup environment and use the existing Change review screen for authorized approval and publication.

### Local Qwen pilot

On the development PC, the local pilot runs the official Qwen3-4B Q4_K_M weights with llama.cpp b12456 and the NVIDIA Vulkan device. The model, runtime, and local endpoint key live under the ignored `.local/model-pilot` directory. The endpoint binds to `127.0.0.1` and requires its local key. This pilot validates text workflows in an isolated database. [Qwen model and weights](https://huggingface.co/Qwen/Qwen3-4B-GGUF) · [llama.cpp release](https://github.com/ggml-org/llama.cpp/releases/tag/b12456)

On this PC, restart the downloaded model server from the project root when its loopback port is free.

```powershell
& .\.local\model-pilot\llama-b12456-vulkan\llama-server.exe `
    -m .\.local\model-pilot\Qwen3-4B-Q4_K_M.gguf --alias Qwen3-4B-local `
    --device Vulkan0 -ngl 99 -c 4096 --parallel 1 --temp 0 --reasoning off `
    --reasoning-budget 0 --api-key-file .\.local\model-pilot\local-model-key `
    --cors-origins localhost --host 127.0.0.1 --port 8090
```

In a second terminal, load `. .\.local\model-pilot\Set-LocalQwenEnvironment.ps1` before starting the pilot worker or the acceptance script. The saved Chinese and English acceptance reports are under `.local/benchmarks/qwen-real-zh-final` and `.local/benchmarks/qwen-real-en-final`. Each report records a successful catalog lookup and a proposed description edit. Both verify that the official catalog and version history stay unchanged until review.

## Evaluation

Run pytest against a PostgreSQL database with a name ending in `_test`. The product workflow tests route both model protocols through LangGraph and the worker using a loopback HTTP fixture and PostgreSQL. They cover timeouts, rate limits, invalid model outputs, actual usage fields on the HTTP response, and employee and owner review permissions. A deployed model's quality requires a labelled evaluation against that model.

Run the [orchestration comparison](langgraph-comparison.md) to exercise the live API and worker with an isolated synthetic catalog, export role traces, and measure verified completion, latency, token use, and provider cost.

For labelled API runs, supply `benchmarks/agent_eval.py` a JSON array of task annotations. Each entry includes `task_id` and `accepted_statuses`. Optional `fields` contains `draft_id`, `attribute` and `value`. Optional `candidates` contains product IDs and optional variant IDs. `change_fields` supplies the exact expected change operations. `required_tools` lists expected successful calls. `must_not_propose` marks an ambiguity case that must retain a human choice before proposal. `SPECSYNC_AGENT_EVAL_TOKEN` comes from the task operator and is never written to the report.

```powershell
uv run --locked python benchmarks/agent_eval.py --base-url http://127.0.0.1:8000 --manifest .local/m3-eval/cases.json --output .local/m3-eval/results.json
```

The report labels observed providers and distinguishes field exactness, candidate precision/recall, unexpected proposals, exact changes, tool checks and status checks. Human intervention and elapsed time are snapshot observations. Reported cost uses visible model traces and configured prices. Evaluation of real multilingual or handwritten documents and production prices needs labelled approved samples and provisioned regional model credentials. Email, WhatsApp Business and WeCom require separate authorized adapters and credentials. Inventory and customer prices stay unknown in the absence of an authoritative feed.
