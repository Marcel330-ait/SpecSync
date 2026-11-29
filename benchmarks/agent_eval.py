"""Score existing SpecSync runs against annotated tasks using the authenticated API."""

import argparse
import json
import os
from datetime import datetime
from pathlib import Path
from statistics import mean
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import Field, JsonValue
from specsync.schemas import Input


class ExpectedField(Input):
    draft_id: UUID
    attribute: str
    value: JsonValue


class ExpectedCandidate(Input):
    product_id: UUID
    variant_id: UUID | None = None


class EvaluationCase(Input):
    task_id: UUID
    accepted_statuses: list[str] = Field(min_length=1)
    fields: list[ExpectedField] = Field(default_factory=list)
    candidates: list[ExpectedCandidate] | None = None
    change_fields: dict[str, JsonValue] | None = None
    required_tools: list[str] = Field(default_factory=list)
    must_not_propose: bool = False


def read_json(client: httpx.Client, path: str, **params) -> dict:
    response = client.get(path, params=params)
    response.raise_for_status()
    return response.json()


def field_result(client: httpx.Client, job_id: str, fields: list[ExpectedField]) -> int:
    found = 0
    for draft_id in {field.draft_id for field in fields}:
        path = f"imports/{job_id}/drafts/{draft_id}"
        page = read_json(client, path, claim_limit=200)
        claims = page["claims"]
        while cursor := page.get("next_claim_cursor"):
            page = read_json(client, path, claim_limit=200, claim_cursor=cursor)
            claims.extend(page["claims"])
        found += sum(
            any(
                claim["attribute_path"] == field.attribute and claim["proposed_value"] == field.value
                for claim in claims
            )
            for field in fields
            if field.draft_id == draft_id
        )
    return found


def evaluate(client: httpx.Client, cases: list[EvaluationCase]) -> dict:
    completed = human = correct_fields = field_count = unexpected_proposals = negative_cases = 0
    candidate_hits = returned_candidates = expected_candidates = 0
    change_hits = expected_changes = correct_tools = expected_tools = 0
    latencies, costs = [], []
    providers = set()
    reports = []
    for case in cases:
        task = read_json(client, f"agent/tasks/{case.task_id}")
        result = task["result"]
        traces = [trace for execution in task["executions"] for trace in execution["trace"]]
        completed += task["status"] in case.accepted_statuses
        human += task["status"] in {"waiting_for_review", "waiting_for_input"} or bool(result.get("change_set_id"))
        providers.update(trace["provider"] for trace in traces if "provider" in trace)
        latencies.append(
            (
                datetime.fromisoformat(task["finished_at"] or task["updated_at"])
                - datetime.fromisoformat(task["created_at"])
            ).total_seconds()
        )
        costs.append(sum(trace.get("cost_micros", 0) for trace in traces if trace.get("kind") == "model"))
        observed_tools = {
            trace["name"] for trace in traces if trace.get("kind") == "tool" and trace.get("status") == "succeeded"
        }
        expected_tools += len(set(case.required_tools))
        correct_tools += len(set(case.required_tools) & observed_tools)
        if case.fields:
            field_count += len(case.fields)
            if job_id := result.get("import_job_id"):
                correct_fields += field_result(client, str(UUID(job_id)), case.fields)
        if case.candidates is not None:
            rows = result.get("candidates", []) + [
                candidate for group in result.get("draft_candidates", []) for candidate in group["candidates"]
            ]
            actual = {(row["product_id"], row.get("variant_id")) for row in rows}
            expected = {
                (str(row.product_id), str(row.variant_id) if row.variant_id else None) for row in case.candidates
            }
            candidate_hits += len(actual & expected)
            returned_candidates += len(actual)
            expected_candidates += len(expected)
        if case.change_fields is not None:
            expected_changes += 1
            if identifier := result.get("change_set_id"):
                change = read_json(client, f"changesets/{UUID(identifier)}")
                fields = {op["field_path"]: op["new_value"] for op in change["operations"]}
                change_hits += fields == case.change_fields
        if case.must_not_propose:
            negative_cases += 1
            unexpected_proposals += bool(result.get("change_set_id"))
        reports.append({"task_id": str(case.task_id), "kind": task["kind"], "status": task["status"]})
    return {
        "providers_observed_in_visible_traces": sorted(providers),
        "annotated_extraction_fields_exact": [correct_fields, field_count],
        "candidate_precision": [candidate_hits, returned_candidates],
        "candidate_recall": [candidate_hits, expected_candidates],
        "unexpected_proposal_in_no_proposal_cases": [unexpected_proposals, negative_cases],
        "exact_changesets": [change_hits, expected_changes],
        "expected_tools_observed": [correct_tools, expected_tools],
        "workflow_status_matches": [completed, len(cases)],
        "human_intervention_at_snapshot": [human, len(cases)],
        "average_reported_cost_usd": mean(costs) / 1_000_000,
        "average_elapsed_seconds_at_snapshot": mean(latencies),
        "cases": reports,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True, help="The SpecSync server origin")
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    address = urlsplit(args.base_url)
    if (
        (
            address.scheme != "https"
            and not (address.scheme == "http" and address.hostname in {"localhost", "127.0.0.1", "::1"})
        )
        or address.username
        or address.password
        or address.query
        or address.fragment
    ):
        parser.error("Use HTTPS or a loopback server URL without credentials")
    token = os.getenv("SPECSYNC_AGENT_EVAL_TOKEN")
    if not token:
        parser.error("Set SPECSYNC_AGENT_EVAL_TOKEN for the operator that ran the tasks")
    cases = [EvaluationCase.model_validate(case) for case in json.loads(args.manifest.read_text(encoding="utf-8"))]
    if not 1 <= len(cases) <= 200:
        parser.error("Provide between 1 and 200 annotated cases")
    with httpx.Client(
        base_url=args.base_url.rstrip("/") + "/api/v1/",
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
        trust_env=False,
    ) as client:
        report = evaluate(client, cases)
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(report, output, indent=2)
        output.write("\n")


if __name__ == "__main__":
    main()
