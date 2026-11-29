# SpecSync agent workflows

## Roles and execution boundary

```mermaid
flowchart LR
    Request["Authenticated request"] --> API["FastAPI task and review endpoints"]
    API --> Queue["PostgreSQL agent_tasks"]
    Queue --> Worker["Worker · current actor, lease and deadline"]
    Worker --> Orchestrator
    subgraph Roles["Agent roles"]
        Orchestrator["01 Orchestrator"] --> Document["02 Document"]
        Orchestrator --> Catalog["03 Catalog"]
        Catalog --> Change["04 Change"]
        Orchestrator --> Sourcing["05 Sourcing"]
        Sourcing --> Communication["06 Communication"]
        Orchestrator --> Doctor["07 Doctor · baseline diagnostics"]
    end
    Orchestrator --> Checkpoints["PostgresSaver · specsync_graph"]
    Roles --> Tools["Typed role-scoped backend tools"]
    Tools --> Data["Business records and audit log"]
    Reviewer["Human reviewer"] --> API
    API --> Data
```

The worker selects an execution engine from the task's persisted metadata. LangGraph checkpoints record node state and interrupts per workflow thread. Existing business tables record permissions, ChangeSets, product versions, inquiries and messages. The connections commit independently. Authorized mutation and task acknowledgement run inside a fenced worker transaction. Human decisions use the existing authenticated API and business transaction.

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
    Catalog -->|One exact candidate| Prepare["Change · prepare_change"]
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

An ambiguous target requires a choice from the checkpointed candidate list before proposing an edit. Publication can occur only through the review API. A lookup ends after the catalog node and creates no ChangeSet. The Document role reads evidence when the requester references an existing import.

Regenerate Mermaid for the compiled product graph without invoking tools or writing data.

```powershell
uv run --locked python -c "from specsync.agents.product_graph import build_product_graph; print(build_product_graph(None).compile().get_graph().draw_mermaid())"
```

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

`Send` creates one observation branch per selected supplier. Each branch opens a separate read session and returns a typed observation. The reducer joins observations by supplier ID. Worker-side reconciliation checks current consent and the inquiry's stable business identity before it records mock outbound messages. A mock reply or the next due supplier deadline wakes the existing task. Supplier results can include quote replies, timeouts, failures and missing consent. Communication prepares the customer response and the owner approval endpoint records the final mock send.

Regenerate Mermaid for the compiled sourcing graph without invoking tools or writing data.

```powershell
uv run --locked python -c "from specsync.agents.sourcing_graph import build_sourcing_graph; print(build_sourcing_graph(None).compile().get_graph().draw_mermaid())"
```
