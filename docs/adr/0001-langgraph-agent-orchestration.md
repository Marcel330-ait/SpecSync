# ADR 0001. LangGraph for durable agent orchestration

**Status** Accepted

## Context

SpecSync had a PostgreSQL-backed task worker with step dispatch, role-scoped tools, idempotency, review gates, and lease fencing. Its deterministic ingestion continues on this foundation. Interactive workflows require multiple human decisions across worker restarts, and supplier sourcing requires a dynamic number of independent supplier paths with partial results.

The architecture has seven logical roles. A role is a task responsibility and an authorization scope. Roles can share one configured model provider and the same FastAPI, PostgreSQL, and worker deployment.

## Decision

Use LangGraph `StateGraph` for natural-language product management and multi-supplier sourcing. Keep the existing step dispatcher available for the previous supported cases and for tasks created under the baseline engine. Stamp the engine at task creation so an in-flight task stays on its original execution path. Deterministic file parsing, ingestion, and Doctor retain their existing entry points.

Use typed Python state for orchestration and Pydantic validation at inbound intent, tool, and mutation boundaries. Each node enters the appropriate role scope. The product workflow uses conditional routing and explicit human interrupts for target selection and business review. The sourcing workflow uses `Send` for dynamic supplier fan-out, a reducer for the returned observations, and a separate communication review gate.

Persist LangGraph progress via `PostgresSaver` in `specsync_graph` with synchronous durability. A checkpoint thread is scoped to a tenant, a task, and a versioned workflow. A PostgreSQL advisory lock serializes graph advancement for a thread. FastAPI and the worker use the same task interface for user commands, attempts, and execution records across both engines.

## Authority and recovery

The graph holds planning state and human interaction progress. The existing PostgreSQL business tables hold official product, review, supplier message, and task state. PostgreSQL checkpoint writes use a separate connection from business writes. Crash recovery can encounter a durable graph plan whose business transaction did not commit. The worker rechecks the current task state, lease, and requester membership before applying replayable effects. Stable business identities make replay safe. Where an acknowledged business result survives a lost graph checkpoint, rehydrate the graph from the trusted task state and consult the authoritative business records.

Graph nodes call allowlisted tools under the current role and tenant. Their outputs are validated before use. The Change role can propose a ChangeSet. Product publication remains an existing permission-checked, version-checked API transaction. Sourcing uses a database-backed mock adapter with one logical outbound identity per supplier inquiry and a separate human decision for the customer reply.

Attempts, deadline enforcement, retry backoff, cancellation, and stale-worker write protection remain with the existing worker. A cancellation takes away the worker's write authority via its lease fence. An already-running provider call may return or time out after cancellation. Saved planning state alone grants no authority to publish or send a message. The persisted node, model, and tool traces provide local observability without an external tracing account.

## Trade-offs

LangGraph gives us a graph representation, resumable interrupts, and a standard way to fan out and join dynamically. The lightweight dispatcher has fewer dependencies and persistence operations. It remains the simpler fit for deterministic or linear workflows with established task transitions.

The graph integration adds checkpoint schema lifecycle, serialization and state compatibility requirements, connection use, and local latency. Versioning the graph identity constrains upgrades. Measure with an isolated PostgreSQL database and synthetic equivalent cases for each engine. Use dedicated failure tests for the interval between a graph checkpoint and business commit, expired task leases, revoked permissions, repeated resumes, and duplicate supplier message attempts.

An external supplier channel has different delivery guarantees from the mock database adapter. A production channel requires a transactional outbox and a provider idempotency or reconciliation strategy before outbound delivery is enabled. Checkpoint retention and production database capacity need operational policies before an external rollout.

## References

- [Workflow diagrams and transaction boundaries](../langgraph-agent-graph.md)
- [Reproduction commands and measured execution](../langgraph-comparison.md)
- [LangGraph persistence](https://docs.langchain.com/oss/python/langgraph/persistence)
- [LangGraph interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts)
- [LangGraph Graph API and dynamic Send](https://docs.langchain.com/oss/python/langgraph/graph-api#send)
