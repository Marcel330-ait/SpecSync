# SpecSync agent workflows

SpecSync uses agents to interpret catalog requests, connect evidence to product changes, and coordinate sourcing. FastAPI and PostgreSQL retain authority over authorization, catalog publication, and communication records. The workflows below describe source snapshot `9e228c8`.

## Roles and execution boundary

```mermaid
flowchart TD
    Request["Authenticated request"] --> API["FastAPI task and review endpoints"]
    API --> Queue[("PostgreSQL · AgentTask and execution engine")]
    Queue --> Worker["Worker claims a task lease"]
    Worker --> Engine{"Stored execution engine"}
    Engine --> Baseline["Python dispatcher · file intake, Doctor, compatibility paths"]
    Engine --> Graph["LangGraph · product management and sourcing"]
    Baseline --> Tools["Role-scoped backend tools"]
    Graph --> Tools
    Graph -.-> Checkpoints[("PostgresSaver · graph state and interrupts")]
    Tools --> Records[("Business records and audit log")]
    Reviewer["Authorized human reviewer"] --> Review["Review API"]
    Review --> Records
```

The task API defaults catalog and sourcing requests to LangGraph and stores that choice on the task. File intake and Doctor use the baseline Python dispatcher. Both engines use the same Worker, authorization checks, budgets, and execution records. [Task entry](../backend/specsync/agents/api.py#L253) · [Engine dispatch](../backend/specsync/agents/workflows.py#L259) · [Architecture decision](adr/0001-langgraph-agent-orchestration.md)

| Role | Responsibility | Representative operation |
| --- | --- | --- |
| Orchestrator | Interpret a product request or bind an inquiry to its saved message | `interpret_product_request` |
| Document | Read import evidence and run a configured visual review when requested | `get_import_evidence`, `extract_document` |
| Catalog | Query the tenant catalog and resolve product or variant candidates | `search_catalog`, `locate_edit_target` |
| Change | Prepare a reviewable change and track its business status | `propose_field_edit`, `check_change_status` |
| Sourcing | Look for public matches or coordinate selected suppliers | `search_public_product_pages`, `plan_supplier_sourcing` |
| Communication | Prepare a reply and record mock acknowledgments | `prepare_customer_reply` |
| Doctor | Inspect a failed task and requeue eligible work on request | `inspect_and_recover_task` |

Roles are logical responsibilities and authorization scopes. They can share a configured model provider. Workflow code selects the backend tool. `AgentContext.tool()` checks registry membership, role and owner restrictions, and typed inputs and outputs. Model inference may use the `record_result` function interface or structured JSON to return intent or fields. Public sourcing uses the provider's native `web_search` tool through a dedicated adapter. [Tool execution](../backend/specsync/agents/contracts.py#L171) · [Model request format](../backend/specsync/agents/provider.py#L148) · [Web search adapter](../backend/specsync/agents/public_agent_search.py#L88)

## File intake · Baseline dispatcher

```mermaid
flowchart TD
    Input["Supplier file and user instruction"] --> Store["Save original and enqueue import and Agent tasks"]
    Store --> Extract["Import Worker parses and checkpoints batches"]
    Extract --> Evidence[("Drafts and source evidence")]
    Store --> Document["Document checks import status and evidence"]
    Evidence -.-> Document
    Document -->|Import pending or running| Wait["Wait for the Import Worker"]
    Wait --> Document
    Document -->|Results unavailable for review| Failure(["Record the failure"])
    Document -->|Reviewable evidence| Catalog["Catalog finds candidates"]
    Catalog --> Confirm(["Change waits for a human to select a draft"])
    Confirm -->|Valid selection| Proposal["Create a ChangeSet"]
    Proposal --> Review(["Authorized approval or rejection"])
    Review -->|Rejected| Rejected(["Close this proposal"])
    Review -->|Approved| Publish["Separate publication request"]
    Publish -->|Permission, evidence and revision checks pass| Official[("Published product and audit history")]
    Publish -->|Validation fails| Blocked(["Reject this publication request"])
```

`POST /agent/tasks/from-file` links the Agent task to the saved import. The import Worker parses the original, while the Agent presents evidence and candidate matches. An explicitly requested image or PDF page recheck can produce a separate review batch with review-only model claims. Publication checks evidence decisions, the current permissions of the approver and publisher, and the expected product revision. [Upload entry](../backend/specsync/agents/api.py#L275) · [Baseline import steps](../backend/specsync/agents/workflows.py#L172) · [Visual recheck](../backend/specsync/agents/core_tools.py#L215) · [Publication](../backend/specsync/review.py#L666)

## Workflow A · Natural-language product management

```mermaid
flowchart TD
    Start([START]) --> Orchestrator["Orchestrator · interpret_product_request"]
    Orchestrator -->|Saved import supplied| Document["Document · read evidence"]
    Orchestrator -->|Catalog request| Catalog["Catalog · search or locate edit target"]
    Orchestrator -->|Rehydrated proposal| Approval
    Document -->|Evidence available| Catalog
    Document -->|Evidence error| End
    Orchestrator -->|Unsupported intent| End
    Catalog -->|Lookup or error| End([END])
    Catalog -->|Unique candidate, complete result| Prepare["Change · prepare_change"]
    Catalog -->|Ambiguous or truncated| Select["Catalog · select_target interrupt"]
    Staff["Employee selects candidate IDs"] -.->|Resume| Select
    Select -->|Valid selection| Prepare
    Select -->|Invalid or absent selection| Select
    Prepare --> Approval["Change · approval interrupt"]
    Approval -->|Review or publish pending| Approval
    Approval -->|Published, rejected or conflicted| End
    Approval -.->|Worker applies proposal| ChangeSet["Version-checked ChangeSet"]
    Reviewer["Authorized reviewer"] --> ReviewAPI["Approve / reject / publish API"]
    ReviewAPI --> ChangeSet
    ChangeSet -.->|Read current outcome on resume| Approval
```

Supported operations include lookup, product or variant rename, product description update, and variant color update. The application checks that the inferred target and proposed value are grounded in the instruction. An ambiguous target requires a selection from the saved candidates. LangGraph checkpoints the proposal and its interrupt, then the Worker creates the ChangeSet on the business connection. A later resume reads the business status, including a proposal recovered from an acknowledged task result. [Intent and graph](../backend/specsync/agents/product_graph.py#L135) · [ChangeSet reconciliation](../backend/specsync/agents/product_graph.py#L296) · [Product workflow tests](../tests/test_langgraph_product.py)

## Workflow B · Multi-supplier sourcing

```mermaid
flowchart TD
    Inbound["Mock customer request"] --> Preflight["Worker · acknowledge and check catalog"]
    Preflight --> Start([START])
    Start --> Orchestrator["Orchestrator · scope to the saved message"]
    Orchestrator --> Plan["Sourcing · load selected suppliers"]
    Plan -->|Send| First["Supplier branch · A"]
    Plan -->|Send| Second["Supplier branch · B"]
    Plan -->|Send| More["Supplier branch · N"]
    First --> Aggregate["Sourcing · aggregate observations by supplier ID"]
    Second --> Aggregate
    More --> Aggregate
    Plan -->|Missing information or consent| Wait
    Plan -->|No supplier work| Draft
    Aggregate -->|Replies outstanding or scope blocked| Wait["Sourcing · wait interrupt"]
    Wait -.->|Fenced worker reconciles sends| Inquiries["Consented mock inquiries"]
    Wake["Reply, expiry or manual scope review"] -.->|Resume| Wait
    Wait -->|Refresh supplier state| Plan
    Aggregate -->|Partial or complete outcomes ready| Draft["Communication · summarize for review"]
    Draft --> End([END])
    Draft -.->|Worker saves draft| Review["Customer reply pending Owner review"]
    Review -->|Owner approval API| Outbound["Approved mock reply"]
```

`Send` creates one read branch per selected supplier. The reducer joins observations by supplier ID. Worker-side reconciliation checks current consent and the inquiry's stable business identity before recording mock outbound messages. A correlated reply or the next supplier deadline wakes the existing task. Supplier outcomes preserve replies, timeouts, failures, and missing consent. The Owner's separate approval action records mock customer delivery. [Graph and waits](../backend/specsync/agents/sourcing_graph.py#L121) · [Reconciliation](../backend/specsync/agents/sourcing_tools.py#L157) · [Partial results and replay tests](../tests/test_langgraph_sourcing.py)

## Workflow C · Gmail and public sourcing

```mermaid
flowchart TD
    Intake["Authorized Gmail sync · read-only scope"] --> Store["Deduplicate eligible mail and save an inquiry"]
    Store --> Query{"Recognized product query and automatic sourcing enabled?"}
    Query -->|Yes| Bind["Orchestrator binds the inquiry"]
    Query -->|No| Review(["Owner confirms a public product description"])
    Review --> Bind
    Bind --> Catalog["Catalog checks exact active names and verified style codes"]
    Catalog -->|Internal match| Draft["Communication prepares a reply"]
    Catalog -->|No internal match| Config{"Public web search configured?"}
    Config -->|Yes| Web["Sourcing calls OpenAI web search with the product query"]
    Config -->|No| Unavailable["Record web search unavailable"]
    Web -->|Sources or empty result| Draft
    Unavailable --> Draft
    Draft --> Pending[("Save research and a reply pending review")]
```

The pilot can import a labeled first message and eligible follow-ups from the same sender on a tracked thread. A qualifying budget reply may reuse an earlier product description. The web adapter receives the public product query. Email bodies, attachments, and budget comparisons stay within the application. Transient search failures enter the Worker retry policy. A successful graph execution means it saved the draft with communication status `pending_review`. The Gmail scope remains read-only. [Gmail sync](../backend/specsync/agents/gmail_api.py#L296) · [Automatic task eligibility](../backend/specsync/agents/gmail_sourcing_intake.py#L187) · [Catalog-first graph](../backend/specsync/agents/public_sourcing_graph.py#L190) · [Gmail sourcing tests](../tests/test_gmail_public_sourcing.py)

## Checkpoints, recovery, and observability

```mermaid
flowchart TD
    Task["Due task"] --> Lease["Claim lease and validate active membership"]
    Lease --> Step["Execute a node or baseline step"]
    Step -.->|LangGraph progression| GraphState[("Checkpoint state on its own connection")]
    GraphState -->|Valid resume or unfinished execution| Step
    Step -->|Business result| Fence{"Lease and authority still valid?"}
    Fence -->|Yes| Write[("Commit business effects and task status together")]
    Fence -->|No| Block(["Reject the write"])
    Step -->|Retryable error within limits| Retry["Backoff and requeue"]
    Retry --> Task
    Step -->|Terminal failure| Fail["Owner can request Doctor diagnosis"]
    Fail -->|Eligible failure and retry requested| Once["Requeue once through Doctor"]
    Once --> Task
    Fail -->|Conditions unmet| Escalate(["Report the outcome for review"])
    Step -.-> Events[("Ordered node, tool, model, and handoff events")]
    Write -.-> Events
    Events --> Workshop["Agent Workshop · live events and replay"]
```

LangGraph checkpoints are keyed by company, task, and versioned workflow. A PostgreSQL advisory lock serializes advancement of a graph thread. Business changes and task status commit in one separate transaction after the Worker rechecks its lease and the requester's membership. A restart can encounter a graph checkpoint ahead of the business write. The Worker reconciles the plan with committed records and uses stable business identities during replay. [Graph state and resume](../backend/specsync/agents/graph_runtime.py#L106) · [Worker transaction](../backend/specsync/agents/runtime.py#L423) · [Checkpoint recovery test](../tests/test_langgraph_product.py#L108)

The Workshop reads ordered events over authenticated SSE and can replay saved history. Node completion reports execution progress. Catalog publication and mock delivery are confirmed through their business records. Doctor is a separate owner-initiated task with a bounded recovery policy. [Workshop events](../backend/specsync/agents/workshop_api.py#L252) · [Doctor](../backend/specsync/agents/doctor.py#L39) · [Runtime tests](../tests/test_langgraph_runtime.py)

See the [agent runtime guide](agent-runtime.md) for setup and task controls, the [Workshop guide](agent-workshop.md) for trace interpretation, and the [engine comparison](langgraph-comparison.md) for benchmark methodology and trade-offs.

## Inspect compiled graphs

Run from the repository root in PowerShell. The placeholder context is for compiling and rendering the graph definitions.

```powershell
@'
from specsync.agents.contracts import AgentContext
from specsync.agents.product_graph import build_product_graph
from specsync.agents.public_sourcing_graph import _build_graph as build_public_graph
from specsync.agents.sourcing_graph import build_sourcing_graph

context = AgentContext(
    db=None, storage=None, actor=None, task=None, role="orchestrator",
    provider=None, reserve=lambda *_: None, traces=[],
)
for build in (build_product_graph, build_sourcing_graph, build_public_graph):
    print(build(context).compile().get_graph().draw_mermaid())
'@ | uv run --locked python -
```
