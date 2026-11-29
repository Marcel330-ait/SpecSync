import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from time import monotonic
from uuid import UUID

import pytest
from specsync.agents import contracts, runtime
from specsync.models import AgentTask
from test_agent_provider import configure_http_model, graph_reply, model_events
from test_agent_workflows import catalog_fixture, new_task, task_path
from test_langgraph_product import change_count, start
from test_multimodal import drain, get, pdf_bytes, post, upload_file

RENAME_GOAL = "Rename A6326 to Reviewed Jacket."
RENAME = {"operation": "rename_product", "target": "A6326", "new_name": "Reviewed Jacket"}
LOOKUP = {"operation": "lookup", "target": "A6326"}


@pytest.fixture
def failover_servers(monkeypatch):
    primary = {"status": 200, "body": graph_reply("responses", RENAME)}
    fallback = {"status": 200, "body": graph_reply("chat", RENAME)}
    routes = {"/primary": primary, "/fallback": fallback}
    requested_paths = []

    class ModelHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            requested_paths.append(self.path)
            state = routes[self.path]
            if state["status"] is None:
                self.close_connection = True
                return
            body = json.dumps(state["body"]).encode()
            self.send_response(state["status"])
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return

    with ThreadingHTTPServer(("127.0.0.1", 0), ModelHandler) as server:
        endpoint = f"http://127.0.0.1:{server.server_port}"
        configure_http_model(monkeypatch, f"{endpoint}/primary", "responses")
        monkeypatch.setenv("SPECSYNC_AGENT_MODEL", f"primary-{server.server_port}")
        monkeypatch.setenv("SPECSYNC_AGENT_REGION", "test-region")
        monkeypatch.setenv("SPECSYNC_AGENT_AUTO_FAILOVER", "same_region")
        for name, value in {
            "PROVIDER": "chat",
            "ENDPOINT": f"{endpoint}/fallback",
            "MODEL": f"fallback-{server.server_port}",
            "API_KEY": "failover-test-key",
            "INPUT_USD_PER_MILLION": "1",
            "OUTPUT_USD_PER_MILLION": "3",
            "TOOL_CALLING": "1",
            "VERIFIED": "1",
            "REGION": "test-region",
        }.items():
            monkeypatch.setenv(f"SPECSYNC_AGENT_FALLBACK_{name}", value)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield primary, fallback, requested_paths
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize(
    "status,error",
    [(408, "model_timeout"), (429, "model_rate_limited"), (503, "model_transport"), (None, "model_transport")],
)
def test_graph_switches_after_a_transient_error_and_prefers_the_available_route(
    client, seed, db_factory, storage, monkeypatch, failover_servers, status, error
):
    primary, fallback, requests = failover_servers
    primary["status"] = status
    product_id, _ = catalog_fixture(db_factory, seed)
    path = task_path(start(client, seed, RENAME_GOAL))

    assert runtime.run_agent_once(db_factory, storage)

    task = get(client, seed.employee, path)
    assert task["execution_engine"] == "langgraph" and task["status"] == "waiting_for_review"
    assert task["budget"]["model_calls_used"] == 2
    assert task["result"]["graph_checkpoint_id"] and change_count(db_factory) == 1
    assert requests == ["/primary", "/fallback"]
    failed, worked = model_events(task)
    assert (failed["provider"], failed["status"], failed["error_code"]) == ("responses", "failed", error)
    assert (worked["provider"], worked["status"], worked["cost_micros"]) == ("chat", "succeeded", 175)
    assert (worked["input_tokens"], worked["output_tokens"]) == (100, 25)

    change_path = f"/changesets/{task['result']['change_set_id']}"
    assert get(client, seed.employee, change_path)["status"] == "proposed"
    post(client, seed.employee, change_path + "/approve", 403)
    post(client, seed.owner, change_path + "/publish", 409)
    assert get(client, seed.employee, f"/products/{product_id}")["name"] == "Workshop Jacket"

    primary.update(status=200, body=graph_reply("responses", LOOKUP))
    fallback["body"] = graph_reply("chat", LOOKUP)
    lookup_path = task_path(start(client, seed, "Find product A6326."))
    assert runtime.run_agent_once(db_factory, storage)
    lookup = get(client, seed.employee, lookup_path)
    assert lookup["status"] == "succeeded" and lookup["budget"]["model_calls_used"] == 1
    assert [row["product_id"] for row in lookup["result"]["lookup"]["items"]] == [product_id]
    assert requests == ["/primary", "/fallback", "/fallback"] and change_count(db_factory) == 1

    monkeypatch.setattr(contracts, "monotonic", lambda: monotonic() + runtime._model_health.cooldown_seconds + 1)
    recovered_path = task_path(start(client, seed, "Find product A6326."))
    assert runtime.run_agent_once(db_factory, storage)
    recovered = get(client, seed.employee, recovered_path)
    assert recovered["status"] == "succeeded" and recovered["budget"]["model_calls_used"] == 1
    assert requests == ["/primary", "/fallback", "/fallback", "/primary"]


@pytest.mark.parametrize("status,error", [(401, "model_provider_rejected"), (200, "model_output_invalid")])
def test_graph_does_not_reissue_rejected_or_invalid_model_requests(
    client, seed, db_factory, storage, failover_servers, status, error
):
    primary, _, requests = failover_servers
    primary.update(status=status, body=graph_reply("responses", RENAME, tool_name="publish_changeset"))
    catalog_fixture(db_factory, seed)
    path = task_path(start(client, seed, RENAME_GOAL))

    assert runtime.run_agent_once(db_factory, storage)

    task = get(client, seed.employee, path)
    assert task["status"] == "failed" and task["error_code"] == error
    assert task["budget"]["model_calls_used"] == 1
    assert requests == ["/primary"] and change_count(db_factory) == 0
    [failed] = model_events(task)
    assert failed["provider"] == "responses" and failed["error_code"] == error


def test_graph_queues_its_existing_retry_after_both_routes_fail(client, seed, db_factory, storage, failover_servers):
    primary, fallback, requests = failover_servers
    primary["status"], fallback["status"] = 503, 429
    catalog_fixture(db_factory, seed)
    path = task_path(start(client, seed, RENAME_GOAL))

    assert runtime.run_agent_once(db_factory, storage)

    task = get(client, seed.employee, path)
    assert task["status"] == "queued" and task["error_code"] == "model_rate_limited"
    assert task["budget"]["model_calls_used"] == 2
    assert [event["error_code"] for event in model_events(task)] == ["model_transport", "model_rate_limited"]
    assert requests == ["/primary", "/fallback"] and change_count(db_factory) == 0


def test_graph_reserves_the_alternate_call_against_the_same_budget(client, seed, db_factory, storage, failover_servers):
    primary, _, requests = failover_servers
    primary["status"] = 429
    catalog_fixture(db_factory, seed)
    submission = start(client, seed, RENAME_GOAL)
    with db_factory.begin() as db:
        db.get(AgentTask, UUID(submission["task_id"])).max_model_calls = 1

    assert runtime.run_agent_once(db_factory, storage)

    task = get(client, seed.employee, task_path(submission))
    assert task["status"] == "failed" and task["error_code"] == "agent_model_budget_exceeded"
    assert task["budget"]["model_calls_used"] == 1
    assert requests == ["/primary"] and change_count(db_factory) == 0


@pytest.mark.parametrize(
    "mode,allow_switch", [("disabled", False), ("same_region", False), ("catalog_cross_region", True)]
)
def test_graph_cross_region_switch_requires_the_catalog_opt_in(
    client, seed, db_factory, storage, monkeypatch, failover_servers, mode, allow_switch
):
    primary, _, requests = failover_servers
    primary["status"] = 503
    monkeypatch.setenv("SPECSYNC_AGENT_AUTO_FAILOVER", mode)
    monkeypatch.setenv("SPECSYNC_AGENT_FALLBACK_REGION", "other-region")
    catalog_fixture(db_factory, seed)
    path = task_path(start(client, seed, RENAME_GOAL))

    assert runtime.run_agent_once(db_factory, storage)

    task = get(client, seed.employee, path)
    assert task["status"] == ("waiting_for_review" if allow_switch else "queued")
    assert requests == (["/primary", "/fallback"] if allow_switch else ["/primary"])
    assert change_count(db_factory) == int(allow_switch)


def test_cross_region_cloud_pair_handles_only_catalog_tasks(
    client, seed, db_factory, storage, monkeypatch, failover_servers
):
    _, _, requests = failover_servers
    monkeypatch.setenv("SPECSYNC_AGENT_AUTO_FAILOVER", "catalog_cross_region")
    monkeypatch.setenv("SPECSYNC_AGENT_FALLBACK_REGION", "other-region")
    upload = upload_file(client, seed, "scan.pdf", "application/pdf", pdf_bytes(["Name: Sample Parka"]))
    drain(db_factory, storage)
    task = new_task(
        client,
        seed.employee,
        "product_ingestion",
        "Check the selected page",
        import_job_id=upload["job_id"],
        model_assist=True,
    )
    drain(db_factory, storage)
    detail = get(client, seed.employee, task_path(task))
    assert detail["status"] == "waiting_for_review"
    assert detail["result"]["model_outcome"] == "model_unavailable"
    assert detail["result"]["summary"]["draft_count"] == 1
    assert detail["budget"]["model_calls_used"] == 0
    assert requests == []
