"""Verify configured model lookup and an unpublished edit against a synthetic catalog."""

import argparse
import json
import os
import re
import socket
import subprocess
import sys
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from time import perf_counter
from urllib.parse import urlsplit

import httpx
import sqlalchemy as sa
from langgraph_comparison import (
    ScenarioFailure,
    api,
    measured_run,
    seed_actor_pair,
    seed_variant_fixture,
    verify,
    wait_for_task,
)
from run import local_process, runtime_env, verify_benchmark_database, wait_for_http
from specsync.agents.contracts import NETWORK_ERRORS, ModelNetworkHealth
from specsync.agents.provider import HttpProvider, configured_automatic_fallback, configured_provider
from specsync.db import session_factory
from sqlalchemy.engine import make_url

CODE = "SPEC-LIVE-4821"
FAULT_KEY = "specsync-benchmark-primary-fault"
SCENARIOS = {
    "en": (f"Find product {CODE}.", f"Update the description of {CODE} to", "Lightweight field jacket"),
    "zh": (f"查询商品 {CODE}。", f"把 {CODE} 的商品描述改为", "轻便户外夹克"),
}


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", required=True, help="New directory name under .local/benchmarks")
    parser.add_argument("--language", choices=SCENARIOS, default="en")
    parser.add_argument("--port", type=int, default=18087)
    parser.add_argument("--timeout", type=int, default=90, help="Maximum seconds per task transition")
    parser.add_argument(
        "--exercise-failover",
        action="store_true",
        help="Inject a local HTTP 503 for the worker's primary route and call its configured alternate",
    )
    args = parser.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", args.label) or not 1024 <= args.port <= 65535 or args.timeout < 1:
        parser.error("Choose a valid label, loopback port, and positive timeout")
    args.provider = configured_provider()
    if not isinstance(args.provider, HttpProvider):
        parser.error("Configure a chat or responses HTTP model before starting acceptance")
    args.alternate = None
    if args.exercise_failover:
        alternate = configured_automatic_fallback("catalog_edit")
        if not isinstance(alternate, HttpProvider) or alternate.endpoint == args.provider.endpoint:
            parser.error("Configure automatic catalog failover with a distinct HTTP alternate before exercising it")
        args.alternate = alternate
    args.database_url = os.getenv("SPECSYNC_BENCHMARK_DATABASE_URL", "")
    try:
        database = make_url(args.database_url)
    except (sa.exc.ArgumentError, ValueError):
        parser.error("Set SPECSYNC_BENCHMARK_DATABASE_URL privately using the benchmark database helper")
    if (
        database.get_backend_name() != "postgresql"
        or database.host not in ("127.0.0.1", "localhost", "::1")
        or not re.fullmatch(r"specsync_benchmark(?:_[a-z0-9_]+)?", database.database or "")
        or database.query
    ):
        parser.error("Use a dedicated loopback PostgreSQL database named specsync_benchmark or specsync_benchmark_*")
    args.database_name = database.database
    args.source_root = Path(__file__).resolve().parents[1]
    return args


@dataclass
class PrimaryFault:
    endpoint: str
    requests: list[float] = field(default_factory=list)


@contextmanager
def inject_primary_fault():
    class FaultHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            if self.headers.get("Authorization") != f"Bearer {FAULT_KEY}" or not 0 < length <= 128 * 1024:
                self.send_error(400)
                return
            self.rfile.read(length)
            fault.requests.append(perf_counter())
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), FaultHandler) as listener:
        fault = PrimaryFault(f"http://127.0.0.1:{listener.server_port}/injected-primary")
        thread = Thread(target=listener.serve_forever, daemon=True)
        thread.start()
        try:
            yield fault
        finally:
            listener.shutdown()
            thread.join()


def run_task(client, headers, args, goal, *, edit):
    started = perf_counter()
    path = None
    try:
        accepted = api(
            client,
            headers,
            "/agent/tasks",
            body={"kind": "catalog_edit", "goal": goal, "execution_engine": "langgraph"},
            status=202,
        )
        path = f"/agent/tasks/{accepted['task_id']}"
        verify(accepted["execution_engine"] == "langgraph", "Expected the LangGraph execution engine")
        task = wait_for_task(
            client,
            headers,
            path,
            "waiting_for_review" if edit else "succeeded",
            args.timeout,
            result_key="change_set_id" if edit else None,
        )
        return task, task_measurements(task, started)
    except ScenarioFailure as error:
        if path:
            with suppress(ScenarioFailure):
                error.measurements = task_measurements(api(client, headers, path), started, completed=False)
        raise


def task_measurements(task, started, *, completed=True):
    return {
        "task_id": task["task_id"],
        "task_status": task["status"],
        **measured_run(task, {"end_to_end_ms": round((perf_counter() - started) * 1000, 2)}, completed=completed),
    }


def verify_provider_route(case, args, *, fault, edit):
    trace = [
        (event.get("provider"), event.get("model"), event.get("status"), event.get("error_code"))
        for entry in case["trace"]
        for event in entry["events"]
        if event.get("kind") == "model"
    ]
    if fault is None:
        verify(
            (args.provider.name, args.provider.model, "succeeded", None) in trace,
            "No successful model trace matched the configured HTTP provider and model",
        )
        return

    failed = (args.provider.name, args.provider.model, "failed", "model_transport")
    recovered = (args.alternate.name, args.alternate.model, "succeeded", None)
    calls = len(fault.requests)
    if not edit:
        verify(
            calls == 1 and trace == [failed, recovered], "Expected one primary HTTP 503 followed by alternate success"
        )
        verify(case["model_calls"] == 2, "The lookup did not account for both model attempts")
        case["failover"] = "recovered_on_alternate"
        return

    verify(
        trace
        and trace[-1] == recovered
        and all(
            event == failed or (event[:3] == (*recovered[:2], "failed") and event[3] in NETWORK_ERRORS)
            for event in trace[:-1]
        ),
        "Expected the alternate to complete the follow-up after only transient failures",
    )
    verify(case["model_calls"] == len(trace), "The follow-up did not account for every model attempt")
    if failed[:2] != recovered[:2]:
        verify(calls == 1 + trace.count(failed), "The follow-up trace does not match the injected fault count")
    if trace[0] == failed:
        # A remote lookup or queue wait can consume the entire cooldown before the first follow-up attempt.
        cooldown = ModelNetworkHealth().cooldown_seconds
        verify(
            calls >= 2 and fault.requests[1] - fault.requests[0] >= cooldown,
            "The follow-up tried the primary before its cooldown expired",
        )
        case["failover"] = "recovered_after_cooldown_expired"
    else:
        case["failover"] = "preferred_alternate"
    case["failed_model_calls"] = len(trace) - 1


def run_acceptance(client, tenant, args, product_id, *, fault=None):
    staff = tenant.employee_headers
    product_path = f"/products/{product_id}"
    before = api(client, staff, product_path)
    history = api(client, staff, product_path + "/versions")
    lookup_goal, edit_prefix, new_value = SCENARIOS[args.language]
    edit_goal = f"{edit_prefix}{new_value}。" if args.language == "zh" else f"{edit_prefix} {new_value}."
    cases = {}

    for key, goal in (("lookup", lookup_goal), ("edit", edit_goal)):
        edit = key == "edit"
        case = {}
        try:
            task, case = run_task(client, staff, args, goal, edit=edit)
            verify_provider_route(case, args, fault=fault, edit=edit)
            result = task["result"]
            if edit:
                change_id = result["change_set_id"]
                case["change_set_id"] = change_id
                verify_pending_edit(client, staff, change_id, product_id, before["revision"], new_value, case)
            else:
                matches = [item["product_id"] for item in result.get("lookup", {}).get("items", [])]
                case["matched_product_ids"] = matches
                verify(matches == [product_id], "Lookup did not return precisely the seeded product")
                verify(api(client, staff, "/changesets")["items"] == [], "Lookup unexpectedly created a ChangeSet")
            verify(api(client, staff, product_path) == before, "Published product changed before human review")
            verify(api(client, staff, product_path + "/versions") == history, "Published version history changed")
        except ScenarioFailure as error:
            case = {**case, **error.measurements, "completed_and_verified": False, "failed_at": str(error)}
        cases[key] = case

    return cases


def describe_provider(provider):
    return {
        "provider_adapter": provider.name,
        "model": provider.model,
        "endpoint_scope": "loopback"
        if urlsplit(provider.endpoint).hostname in {"localhost", "127.0.0.1", "::1"}
        else "remote",
    }


def verify_pending_edit(client, staff, change_id, product_id, revision, new_value, case):
    path = f"/changesets/{change_id}"
    change = api(client, staff, path)
    verify(change["status"] == "proposed", "Edit did not stop at a proposed ChangeSet")
    verify(change["product_id"] == product_id and change["variant_id"] is None, "Incorrect ChangeSet target")
    verify(change["expected_product_revision"] == revision, "Incorrect ChangeSet base revision")
    expected = [("description", new_value)]
    verify(
        [(op["field_path"], op["new_value"]) for op in change["operations"]] == expected,
        "Incorrect ChangeSet operation",
    )
    api(client, staff, path + "/approve", body={}, status=403)
    blocked = api(client, staff, path + "/publish", body={}, status=409)
    verify(blocked.get("code") == "changeset_state_conflict", "Publish did not enforce the approval gate")
    changes = api(client, staff, "/changesets")["items"]
    verify(
        [(row["change_set_id"], row["status"]) for row in changes] == [(change_id, "proposed")],
        "Unexpected ChangeSet count or status",
    )
    case.update(change_set_status="proposed", employee_approval_http=403, unapproved_publish_http=409)


def main():
    args = parse_args()
    output = args.source_root / ".local" / "benchmarks" / args.label
    output.mkdir(parents=True, exist_ok=False)
    env = runtime_env(args, output)
    env.update(
        SPECSYNC_AGENT_PROVIDER=args.provider.name, SPECSYNC_VISION_PROVIDER="disabled", SPECSYNC_LOCAL_PILOT="0"
    )
    if not args.exercise_failover:
        env["SPECSYNC_AGENT_AUTO_FAILOVER"] = "disabled"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", args.port))

    engine = sa.create_engine(args.database_url, hide_parameters=True)
    try:
        verify_benchmark_database(engine)
        subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"], cwd=args.source_root, env=env, check=True)
        with engine.connect() as connection:
            existing = connection.execute(sa.text("SELECT count(*) FROM companies")).scalar_one()
        if existing:
            raise RuntimeError("Use a fresh dedicated benchmark database")
        factory = session_factory(engine)
        tenant = seed_actor_pair(factory, engine)
        product_id, _ = seed_variant_fixture(factory, tenant, CODE)
        with ExitStack() as stack:
            fault = stack.enter_context(inject_primary_fault()) if args.exercise_failover else None
            worker_env = (
                dict(env, SPECSYNC_AGENT_ENDPOINT=fault.endpoint, SPECSYNC_AGENT_API_KEY=FAULT_KEY) if fault else env
            )
            server = stack.enter_context(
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
            wait_for_http(client, server)
            stack.enter_context(local_process(args, worker_env, output, "worker.log", "-m", "specsync.worker"))
            cases = run_acceptance(client, tenant, args, product_id, fault=fault)
    finally:
        engine.dispose()

    report = {
        "database": args.database_name,
        "company_id": str(tenant.company_id),
        "product_id": product_id,
        "language": args.language,
        **describe_provider(args.provider),
        "cases": cases,
    }
    if fault:
        report["primary_injection"] = {
            "endpoint_scope": "loopback",
            "http_status": 503,
            "requests": len(fault.requests),
        }
        report["alternate"] = describe_provider(args.alternate)
    (output / "result.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {**report, "cases": {key: {k: v for k, v in case.items() if k != "trace"} for key, case in cases.items()}},
            indent=2,
        )
    )
    print(f"Report: {output / 'result.json'}")
    return 0 if all(case["completed_and_verified"] for case in cases.values()) else 2


if __name__ == "__main__":
    sys.exit(main())
