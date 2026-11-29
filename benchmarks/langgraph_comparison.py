"""Compare agent engines using the real API, worker, and a synthetic PostgreSQL catalog."""

import argparse
import json
import os
import platform
import re
import socket
import subprocess
import sys
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from datetime import datetime
from importlib.metadata import version
from pathlib import Path
from statistics import median
from time import perf_counter, sleep
from uuid import UUID, uuid4

import httpx
import sqlalchemy as sa
from run import local_process, percentile, runtime_env, seed_tenant, verify_benchmark_database, wait_for_http
from specsync.agents.provider import HttpProvider, configured_provider
from specsync.auth import issue_token
from specsync.db import session_factory
from specsync.models import CompanyMember, Product, ProductVariant, Supplier, SupplierIdentifier
from sqlalchemy.engine import make_url

ENGINES = ("baseline", "langgraph")
TRACE_FIELDS = frozenset(
    {
        "kind",
        "role",
        "name",
        "status",
        "latency_ms",
        "error_code",
        "provider",
        "model",
        "input_tokens",
        "output_tokens",
        "cost_micros",
    }
)
TARGET_NAME = "Men's Casual Jacket"


class ScenarioFailure(RuntimeError):
    def __init__(self, message):
        super().__init__(message)
        self.measurements = {}


def verify(condition, message):
    if not condition:
        raise ScenarioFailure(message)


@dataclass(frozen=True)
class Tenant:
    company_id: UUID
    owner_id: UUID
    employee_headers: dict[str, str]
    owner_headers: dict[str, str]


def seed_actor_pair(factory, engine):
    company_id, owner_id, (owner_subject, employee_subject) = seed_tenant(engine, 2)
    with factory.begin() as db:
        db.execute(
            sa.update(CompanyMember)
            .where(CompanyMember.company_id == company_id, CompanyMember.user_id == owner_id)
            .values(role="owner")
        )
    return Tenant(
        company_id,
        owner_id,
        {"Authorization": f"Bearer {issue_token(employee_subject, company_id)}"},
        {"Authorization": f"Bearer {issue_token(owner_subject, company_id)}"},
    )


def seed_variant_fixture(factory, tenant, code):
    with factory.begin() as db:
        supplier = Supplier(company_id=tenant.company_id, display_name="Synthetic Agent Supplier")
        product = Product(company_id=tenant.company_id, name="Workshop Jacket")
        db.add_all([supplier, product])
        db.flush()
        variants = [
            ProductVariant(
                company_id=tenant.company_id,
                product_id=product.product_id,
                color_label="black",
                material_details=[{"composition_text": "100% Cotton"}],
                specifications={"gsm": 180},
            )
            for _ in range(2)
        ]
        db.add_all(variants)
        db.add(
            SupplierIdentifier(
                company_id=tenant.company_id,
                supplier_id=supplier.supplier_id,
                product_id=product.product_id,
                raw_code=code,
                normalized_code=code.lower(),
                verification_status="verified",
                verified_by=tenant.owner_id,
            )
        )
        db.flush()
        return str(product.product_id), str(variants[0].variant_id)


def api(client, headers, path, *, body=None, status=200, method="POST"):
    try:
        if body is None:
            response = client.get(f"/api/v1{path}", headers=headers)
        else:
            response = client.request(
                method, f"/api/v1{path}", json=body, headers={**headers, "Idempotency-Key": str(uuid4())}
            )
    except httpx.TransportError as exc:
        raise ScenarioFailure(f"HTTP transport: {type(exc).__name__}") from exc
    verify(response.status_code == status, f"Unexpected API status {response.status_code} for {path}")
    return response.json()


def wait_for_task(client, headers, path, expected, timeout, *, result_key=None):
    end = perf_counter() + timeout
    while perf_counter() < end:
        task = api(client, headers, path)
        if task["status"] == expected and (result_key is None or task["result"].get(result_key)):
            return task
        verify(
            task["status"] not in ("failed", "cancelled", "succeeded"),
            f"Unexpected terminal task: {task['status']} ({task['error_code']})",
        )
        sleep(0.08)
    raise ScenarioFailure(f"Timed out waiting for {expected} ({result_key or 'status'})")


def run_catalog(client, tenant, engine_name, code, product_id, variant_id, timeout):
    staff = tenant.employee_headers
    start = perf_counter()
    accepted = api(
        client,
        staff,
        "/agent/tasks",
        body={
            "kind": "catalog_edit",
            "goal": f"Rename the black cotton variant of {code} to {TARGET_NAME}.",
            "execution_engine": engine_name,
        },
        status=202,
    )
    task_path = f"/agent/tasks/{accepted['task_id']}"
    try:
        verify(accepted["execution_engine"] == engine_name, "API selected an unexpected engine")
        return review_catalog(client, tenant, task_path, product_id, variant_id, timeout, start)
    except ScenarioFailure as exc:
        # A failed case may already have incurred provider usage. Fetch its persisted trace.
        with suppress(ScenarioFailure):
            task = api(client, staff, task_path)
            elapsed = {"end_to_end_ms": round((perf_counter() - start) * 1000, 2)}
            exc.measurements = measured_run(task, elapsed, completed=False)
        raise


def review_catalog(client, tenant, task_path, product_id, variant_id, timeout, start):
    staff, owner = tenant.employee_headers, tenant.owner_headers
    selection = wait_for_task(client, staff, task_path, "waiting_for_review", timeout, result_key="selection_required")
    verify(len(selection["result"]["candidates"]) == 2, "Expected two ambiguous candidates")
    verify("change_set_id" not in selection["result"], "Early proposal before target selection")
    selection_ms = (perf_counter() - start) * 1000

    selected = perf_counter()
    api(client, staff, task_path + "/resume", body={"input": {"product_id": product_id, "variant_id": variant_id}})
    proposed = wait_for_task(client, staff, task_path, "waiting_for_review", timeout, result_key="change_set_id")
    change_id = proposed["result"]["change_set_id"]
    change_path = f"/changesets/{change_id}"
    product_path = f"/products/{product_id}"
    change = api(client, staff, change_path)
    verify(change["variant_id"] == variant_id and change["status"] == "proposed", "Incorrect proposal target or status")
    verify(
        [op["new_value"] for op in change["operations"]] == [{"gsm": 180, "display_name": TARGET_NAME}],
        "Unexpected ChangeSet operation",
    )
    before = api(client, staff, product_path)
    verify(all("display_name" not in row["specifications"] for row in before["variants"]), "Early product mutation")
    proposal_ms = (perf_counter() - selected) * 1000

    review = perf_counter()
    api(client, staff, change_path + "/approve", body={}, status=403)
    api(client, owner, change_path + "/approve", body={})
    api(client, owner, change_path + "/publish", body={})
    api(client, staff, task_path + "/resume", body={})
    task = wait_for_task(client, staff, task_path, "succeeded", timeout)
    verify(task["result"].get("change_status") == "published", "Task did not reconcile the published outcome")
    updated = api(client, staff, product_path)
    verify(updated["name"] == before["name"], "Product name changed during variant edit")
    verify(updated["revision"] == before["revision"] + 1, "Product did not advance by one version")
    for row in updated["variants"]:
        expected = {"gsm": 180, "display_name": TARGET_NAME} if row["variant_id"] == variant_id else {"gsm": 180}
        verify(row["specifications"] == expected, "Selected or adjacent variant has unexpected specifications")
    history = api(client, staff, product_path + "/versions")
    verify(
        sum(row["change_set_id"] == change_id for row in history) == 1, "Publish history lacks one definitive version"
    )
    end = perf_counter()
    return task, {
        "request_to_selection_ms": round(selection_ms, 2),
        "selection_to_proposal_ms": round(proposal_ms, 2),
        "review_to_verified_publication_ms": round((end - review) * 1000, 2),
        "end_to_end_ms": round((end - start) * 1000, 2),
    }


def prepare_sourcing(client, tenant, *, multi_supplier):
    staff, owner = tenant.employee_headers, tenant.owner_headers
    connection = api(client, owner, "/connections/mock", body={"external_account_id": str(uuid4())}, status=201)
    customer = api(client, staff, "/customers", body={"display_name": "Synthetic Buyer"}, status=201)
    connection_path = f"/connections/{connection['connection_id']}"
    suppliers = []
    for index in range(3 if multi_supplier else 1):
        supplier = api(client, staff, "/suppliers", body={"display_name": f"Synthetic Mill {index + 1}"}, status=201)[
            "supplier_id"
        ]
        api(
            client, owner, f"{connection_path}/suppliers/{supplier}/consent", body={"opted_in": index < 2}, method="PUT"
        )
        suppliers.append(supplier)
    inbound_path = connection_path + "/mock/inbound"
    routing = (
        {"supplier_ids": suppliers, "supplier_reply_timeout_seconds": 12}
        if multi_supplier
        else {"supplier_id": suppliers[0]}
    )
    receipt = api(
        client,
        owner,
        inbound_path,
        body={
            "provider_message_id": str(uuid4()),
            "external_thread_id": str(uuid4()),
            "customer_id": customer["customer_id"],
            "catalog_query": "Unlisted Cotton Jacket",
            "body_text": "Please source 200 pcs of this style and verify availability.",
            **routing,
        },
        status=201,
    )
    return inbound_path, receipt, suppliers


def outbound(client, owner, conversation_id):
    messages = api(client, owner, f"/conversations/{conversation_id}/messages")
    return [message for message in messages if message["direction"] == "outbound"]


def run_sourcing(client, tenant, engine_name, timeout, *, multi_supplier=False):
    inbound_path, receipt, suppliers = prepare_sourcing(client, tenant, multi_supplier=multi_supplier)
    staff, owner = tenant.employee_headers, tenant.owner_headers
    start = perf_counter()
    accepted = api(
        client,
        staff,
        "/agent/tasks",
        body={
            "kind": "sourcing",
            "goal": "Source a style and prepare a reply.",
            "execution_engine": engine_name,
            "input": {"message_id": receipt["message_id"]},
        },
        status=202,
    )
    verify(accepted["execution_engine"] == engine_name, "API selected an unexpected engine")
    task_path = f"/agent/tasks/{accepted['task_id']}"
    wish_path = f"/wishes/{receipt['wish_id']}"
    wait_for_task(client, staff, task_path, "waiting_for_input", timeout)
    wish = api(client, owner, wish_path)
    inquiries = {row["supplier_id"]: row for row in wish["inquiries"]}
    verify(set(inquiries) == set(suppliers[:2]), "Supplier inquiries did not match current consent")
    verify(all(inquiry["status"] == "sent" for inquiry in inquiries.values()), "Expected saved supplier dispatch")
    dispatch = perf_counter()

    inquiry = inquiries[suppliers[0]]
    reply = {
        "provider_message_id": str(uuid4()),
        "inquiry_id": inquiry["inquiry_id"],
        "supplier_id": suppliers[0],
        "body_text": "We can quote USD 18.50, availability to be confirmed.",
        "quote": {"price_amount": "18.50", "currency": "USD"},
    }
    reply_receipt = api(client, owner, inbound_path, body=reply, status=201)
    verify(api(client, owner, inbound_path, body=reply, status=201) == reply_receipt, "Duplicate inbound reply changed")
    if engine_name == "baseline":
        api(client, staff, task_path + "/resume", body={})
    task = wait_for_task(client, staff, task_path, "succeeded", timeout)
    verify(task["result"]["customer_reply_status"] == "pending_review", "Expected a human communications gate")
    verify("18.50" not in task["result"]["customer_reply_draft"], "Unverified quote leaked to customer draft")
    verify(len(outbound(client, owner, receipt["conversation_id"])) == 1, "Customer reply was sent before approval")
    reply_prepared = perf_counter()

    approval_path = wish_path + "/customer-reply/approve"
    approval_body = {"task_id": accepted["task_id"]}
    api(client, staff, approval_path, body=approval_body, status=403)
    approved = api(client, owner, approval_path, body=approval_body)
    verify(approved["customer_reply_status"] == "sent", "Owner-approved mock delivery did not complete")
    verify(api(client, owner, approval_path, body=approval_body) == approved, "Repeated approval changed delivery")
    verify(len(outbound(client, owner, receipt["conversation_id"])) == 2, "Customer reply did not send exactly once")
    for sent in inquiries.values():
        verify(len(outbound(client, owner, sent["conversation_id"])) == 1, "Supplier inquiry did not send exactly once")
    wish = api(client, owner, wish_path)
    verify(
        len(wish["quotes"]) == 1 and wish["quotes"][0]["verification_status"] == "unverified", "Quote review missing"
    )
    timings = {
        "request_to_supplier_dispatch_ms": round((dispatch - start) * 1000, 2),
        "dispatch_to_customer_preview_ms": round((reply_prepared - dispatch) * 1000, 2),
        "end_to_end_ms": round((perf_counter() - start) * 1000, 2),
    }
    if multi_supplier:
        states = {row["supplier_id"]: row["status"] for row in task["result"]["supplier_results"]}
        expected = dict(zip(suppliers, ("replied", "timed_out", "not_authorized"), strict=True))
        verify(states == expected, "Partial supplier summary lost a reply, timeout or authorization result")
        verify(
            task["result"]["communication_review"]
            == {
                "requires_owner_approval": True,
                "supplier_replies": 1,
                "supplier_timeouts": 1,
                "supplier_failures": 0,
                "suppliers_without_consent": 1,
            },
            "Communication review summary did not reflect the three supplier outcomes",
        )
        timings["supplier_outcomes"] = [states[supplier] for supplier in suppliers]
    return task, timings


def trace_from_task(task):
    ordered = reversed(task["executions"])
    return [
        {
            "role": entry["role"],
            "step": entry["step"],
            "status": entry["status"],
            "attempt": entry["attempt"],
            "error_code": entry["error_code"],
            "elapsed_ms": round(
                (
                    datetime.fromisoformat(entry["finished_at"]) - datetime.fromisoformat(entry["started_at"])
                ).total_seconds()
                * 1000,
                2,
            ),
            "events": [{key: value for key, value in event.items() if key in TRACE_FIELDS} for event in entry["trace"]],
        }
        for entry in ordered
        if entry["finished_at"]
    ]


def summarize(rows):
    successes = [row for row in rows if row["completed_and_verified"]]
    model_events = [
        event for row in rows for entry in row.get("trace", ()) for event in entry["events"] if event["kind"] == "model"
    ]
    model_latencies = [event["latency_ms"] for event in model_events if "latency_ms" in event]
    summary = {
        "attempted": len(rows),
        "verified": len(successes),
        "completion_rate_percent": round(len(successes) / len(rows) * 100, 2),
        "input_tokens": sum(row.get("input_tokens", 0) for row in rows),
        "output_tokens": sum(row.get("output_tokens", 0) for row in rows),
        "reported_cost_micros": sum(row.get("cost_micros", 0) for row in rows),
        "usage_reported_calls": sum(row.get("usage_reported_calls", 0) for row in rows),
        "usage_unknown_calls": sum(row.get("usage_unknown_calls", 0) for row in rows),
        "model_calls": sum(row.get("model_calls", 0) for row in rows),
        "tool_calls": sum(row.get("tool_calls", 0) for row in rows),
    }
    if model_latencies:
        summary["model_latency_ms"] = {
            "median": median(model_latencies),
            "p95_nearest_rank": percentile(model_latencies, 0.95),
        }
    if successes:
        values = [row["end_to_end_ms"] for row in successes]
        summary.update(
            latency_ms={"median": median(values), "p95_nearest_rank": percentile(values, 0.95)},
            worker_elapsed_ms_median=round(median(row["worker_elapsed_ms"] for row in successes), 2),
        )
    return summary


def measured_run(task, phases, *, completed=True):
    trace = trace_from_task(task)
    model_events = [event for entry in trace for event in entry["events"] if event.get("kind") == "model"]
    usage_fields = ("input_tokens", "output_tokens", "cost_micros")
    usage_count = sum(all(key in event for key in usage_fields) for event in model_events)
    reserved_calls = task["budget"]["model_calls_used"]
    return {
        "completed_and_verified": completed,
        **phases,
        "worker_elapsed_ms": round(sum(entry["elapsed_ms"] for entry in trace), 2),
        "model_calls": reserved_calls,
        "tool_calls": task["budget"]["tool_calls_used"],
        "usage_reported_calls": usage_count,
        "usage_unknown_calls": max(reserved_calls, len(model_events)) - usage_count,
        **{key: sum(event.get(key, 0) for event in model_events) for key in usage_fields},
        "trace": trace,
    }


def measure_paired(run_case, runs, *, warmup=True):
    rows = {name: [] for name in ENGINES}
    for index in range(0 if warmup else 1, runs + 1):
        order = ENGINES if index % 2 == 0 else tuple(reversed(ENGINES))
        for name in order:
            try:
                task, phases = run_case(name, index)
            except ScenarioFailure as exc:
                if index == 0:
                    raise RuntimeError(f"{name} warmup failed: {exc}") from exc
                rows[name].append(
                    {"run": index, **exc.measurements, "completed_and_verified": False, "failed_at": str(exc)}
                )
                continue
            if index == 0:
                continue
            rows[name].append({"run": index, **measured_run(task, phases)})
    return {name: {"summary": summarize(rows[name]), "runs": rows[name]} for name in ENGINES}


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", required=True, help="Unique output subdirectory under .local/benchmarks")
    parser.add_argument("--workflow", choices=("all", "catalog_edit", "sourcing"), default="all")
    parser.add_argument(
        "--configured-model",
        action="store_true",
        help="Use the configured HTTP model for synthetic catalog edits. Each run may incur usage charges.",
    )
    parser.add_argument("--runs", type=int, default=5, help="Measured cases per engine")
    parser.add_argument("--port", type=int, default=8021)
    parser.add_argument("--timeout", type=int, default=20, help="Maximum seconds per workflow transition")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", args.label) or not 1 <= args.runs <= 20 or args.timeout < 1:
        parser.error("Choose an alphanumeric label and valid run count and timeout")
    args.model_provider = "fake"
    if args.configured_model:
        if args.workflow != "catalog_edit":
            parser.error("--configured-model requires --workflow catalog_edit")
        provider = configured_provider()
        if not isinstance(provider, HttpProvider):
            parser.error("Configure the agent HTTP provider in the environment before using --configured-model")
        args.model_provider = provider.name
    args.database_url = os.getenv("SPECSYNC_BENCHMARK_DATABASE_URL", "")
    if not args.database_url:
        parser.error("Set SPECSYNC_BENCHMARK_DATABASE_URL privately")
    try:
        url = make_url(args.database_url)
    except (sa.exc.ArgumentError, ValueError):
        parser.error("Set a valid benchmark database URL privately")
    if (
        url.get_backend_name() != "postgresql"
        or url.host not in ("127.0.0.1", "localhost", "::1")
        or not re.fullmatch(r"specsync_benchmark(?:_[a-z0-9_]+)?", url.database or "")
        or url.query
    ):
        parser.error("Use a loopback PostgreSQL database named specsync_benchmark or specsync_benchmark_*")
    args.source_root = Path(__file__).resolve().parents[1]
    return args


def main():
    args = parse_args()
    output = args.source_root / ".local" / "benchmarks" / args.label
    output.mkdir(parents=True, exist_ok=False)
    env = runtime_env(args, output)
    env.update(
        SPECSYNC_AGENT_PROVIDER=args.model_provider, SPECSYNC_VISION_PROVIDER="disabled", SPECSYNC_LOCAL_PILOT="0"
    )
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", args.port))
    engine = sa.create_engine(args.database_url, hide_parameters=True)
    try:
        postgres = verify_benchmark_database(engine)
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=args.source_root, env=env, check=True)
        with engine.connect() as connection:
            schema = connection.execute(sa.text("SELECT version_num FROM alembic_version")).scalar_one()
            existing = connection.execute(sa.text("SELECT count(*) FROM companies")).scalar_one()
        if existing:
            raise RuntimeError("Use a fresh dedicated benchmark database")
        factory = session_factory(engine)
        tenants = {name: seed_actor_pair(factory, engine) for name in ENGINES}
        with ExitStack() as stack:
            api_process = stack.enter_context(
                local_process(
                    args,
                    env,
                    output,
                    "api.log",
                    "-m",
                    "uvicorn",
                    "specsync.main:app",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(args.port),
                    "--log-level",
                    "warning",
                    "--no-access-log",
                )
            )
            client = stack.enter_context(
                httpx.Client(base_url=f"http://127.0.0.1:{args.port}", timeout=10, trust_env=False)
            )
            wait_for_http(client, api_process)
            stack.enter_context(local_process(args, env, output, "worker.log", "-m", "specsync.worker"))
            comparisons = {}
            partial = None
            if args.workflow in ("all", "catalog_edit"):

                def catalog_case(name, index):
                    code = f"A{6326 + index}"
                    product_id, variant_id = seed_variant_fixture(factory, tenants[name], code)
                    return run_catalog(client, tenants[name], name, code, product_id, variant_id, args.timeout)

                comparisons["catalog_edit"] = measure_paired(catalog_case, args.runs, warmup=not args.configured_model)
            if args.workflow in ("all", "sourcing"):

                def sourcing_case(name, _index):
                    return run_sourcing(client, tenants[name], name, args.timeout)

                comparisons["sourcing"] = measure_paired(sourcing_case, args.runs)
                try:
                    task, phases = run_sourcing(
                        client, tenants["langgraph"], "langgraph", args.timeout, multi_supplier=True
                    )
                    partial = measured_run(task, phases)
                except ScenarioFailure as exc:
                    partial = {"completed_and_verified": False, "failed_at": str(exc)}
        result = {
            "python": platform.python_version(),
            "platform": platform.platform(),
            "langgraph": version("langgraph"),
            "postgres": postgres,
            "alembic_revision": schema,
            "model_provider": args.model_provider,
            "workers": 1,
            "warmups_per_engine": 0 if args.configured_model else 1,
            **comparisons,
        }
        if partial is not None:
            result["multi_supplier"] = partial
        (output / "result.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
        summary = {
            workflow: {name: data["summary"] for name, data in engines.items()}
            for workflow, engines in comparisons.items()
        }
        if partial is not None:
            summary["multi_supplier"] = {
                key: partial[key]
                for key in ("completed_and_verified", "end_to_end_ms", "supplier_outcomes", "failed_at")
                if key in partial
            }
        print(json.dumps({"model_provider": args.model_provider, **summary}, indent=2))
        print(f"Report: {output / 'result.json'}")
        paired_success = all(
            data["summary"]["verified"] == args.runs for engines in comparisons.values() for data in engines.values()
        )
        return 0 if paired_success and (partial is None or partial["completed_and_verified"]) else 2
    finally:
        engine.dispose()


if __name__ == "__main__":
    sys.exit(main())
