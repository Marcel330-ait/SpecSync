# SpecSync Agent Workshop

Open **Agent workshop** from the workspace navigation. An individual task also links to its workshop view. The floor shows the selected task, and the counters summarize tasks available to the current account. Select a workstation to inspect its operations, handoffs, and latest recorded step.

Select **Replay execution** to review an earlier run. Use the slider or play through the recorded events, then select **Return to live**.

Each workstation has a distinct standby motion. Recorded assignment and working states drive its larger movements. **Low-power mode** pauses motion while preserving status updates. Motion also follows the browser's reduced-motion preference and pauses when the tab is hidden.

## Event sources

- LangGraph covers instrumented graph nodes, graph handoffs, and their authorized tool and model calls.
- Agent runtime covers the baseline workflows and business transitions, including human review and persisted change proposals.
- Workers report queue and lease transitions. The Import Worker reports actual spreadsheet discovery and extraction separately from agent activity.

The workshop reads the existing task state and the ordered observations stored in `agent_workshop_events`. Each task owns its own sequence, committed in PostgreSQL with the event. Event payloads contain operation names, status and error categories. Raw prompts, provider replies, and document contents are outside the event payload.

A completed sourcing run can have a customer reply awaiting review. The workbench shows that status separately from the execution result, includes it in the review count and active-and-waiting filter, and links to the existing reply draft for that task.

The API uses the same requester and tenant restrictions as the task workspace. The event stream refreshes authorization on each read and releases its database session before transmitting the batch. On reconnect, the client sends the last accepted sequence in `Last-Event-ID`. The event history endpoint supports bounded forward pagination with `after`. Tasks executed before this migration can still be inspected using their existing Task details.

If the live connection remains unavailable, the workshop shows **Updating periodically** and reads ordered events from the same authorized history endpoint. It fetches bounded pages after the last event and periodically tries the live connection again. The execution timeline and replay remain available during the interruption. If access is revoked, the workshop clears the displayed history and stops refreshing that execution.

## Local verification

Apply `uv run --locked alembic upgrade head` in the target environment and restart the API and Worker. The frontend runs with the existing Vite proxy. To verify manually, upload a synthetic supplier workbook in a demo company, open its task in the workshop, and inspect its Import Worker and review events. Create a catalog lookup to see a LangGraph execution, then replay its handoff.

Use the project's dedicated PostgreSQL test database for the backend regressions.

```powershell
uv run --locked pytest tests/test_agent_workshop.py tests/test_workshop_events.py
cd frontend
npm run lint
npm test
npm run build
```

The browser test requires the API, Worker and frontend connected to the same isolated demo database. Seed a disposable company with `infrastructure/seed_web_demo.py`, then pass its `seed.json` to `frontend/tests/workshop_flow.py`. That flow verifies real Import Worker, LangGraph and SSE events using synthetic inputs and the deterministic model provider.
