import json
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from uuid import UUID

import pytest
from specsync.agents import provider as provider_module
from specsync.agents import runtime
from specsync.agents.contracts import AgentFault, ModelImage
from specsync.agents.core_tools import EditIntent, Transcription
from specsync.agents.provider import HttpProvider, configured_provider
from specsync.models import AgentTask
from test_agent_workflows import catalog_fixture, task_path
from test_langgraph_product import change_count, start
from test_multimodal import drain, get, post


@pytest.fixture
def model_server():
    received = []
    state = {"status": 200, "result": {}, "hold": None}

    class ModelServer(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            body = json.dumps(state["result"]).encode()
            status, hold = state["status"], state["hold"]
            if hold is not None:
                hold.wait(3)
            try:
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return

        def log_message(self, *_args):
            return

    with ThreadingHTTPServer(("127.0.0.1", 0), ModelServer) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/model", received, state
        finally:
            server.shutdown()
            thread.join()


def test_responses_tool_call_round_trip_and_limited_authority(model_server):
    endpoint, requests, state = model_server
    provider = HttpProvider("responses", "loopback-test-model", endpoint, Decimal(2), Decimal(6), "dev-test-fixture")
    result = {"operation": "rename_product", "target": "A6326", "new_name": "Review Jacket"}
    state["result"] = {
        "status": "completed",
        "usage": {"input_tokens": 100, "output_tokens": 25},
        "output": [{"type": "function_call", "name": "record_result", "arguments": json.dumps(result)}],
    }
    payload = {"goal": "Rename A6326 to Review Jacket"}
    estimate = provider.estimate(payload, EditIntent, None)
    reply = provider.generate("interpret_catalog_edit", payload, EditIntent, None)
    assert reply.value == result and reply.cost_micros == 350 < estimate[1]
    [request] = requests
    assert not request["store"] and not request["parallel_tool_calls"]
    assert [tool["name"] for tool in request["tools"]] == ["record_result"]
    state["result"]["output"][0]["name"] = "publish_changeset"
    with pytest.raises(AgentFault, match="model_output_invalid"):
        provider.generate("interpret_catalog_edit", payload, EditIntent, None)
    state["status"] = 429
    with pytest.raises(AgentFault, match="model_rate_limited") as error:
        provider.generate("interpret_catalog_edit", payload, EditIntent, None)
    assert error.value.retryable


def test_chat_multimodal_payload_and_locally_validated_json_output(model_server):
    endpoint, requests, state = model_server
    provider = HttpProvider("chat", "loopback-vision", endpoint, Decimal(1), Decimal(1), "dev-test-fixture", True)
    state["result"] = {
        "usage": {"prompt_tokens": 40, "completion_tokens": 12},
        "choices": [
            {
                "finish_reason": "stop",
                "message": {
                    "role": "assistant",
                    "content": '{"lines":[{"text":"Name: Test Jacket"}]}',
                },
            }
        ],
    }
    reply = provider.generate("transcribe_document", {}, Transcription, ModelImage(b"fixture", "image/png"))
    assert reply.value["lines"] == [{"text": "Name: Test Jacket"}]
    [request] = requests
    assert request["response_format"] == {"type": "json_object"}
    image = request["messages"][1]["content"][1]
    assert image["type"] == "image_url" and image["image_url"]["url"].startswith("data:image/png;base64,")


def test_model_fallback_requires_explicit_same_region_configuration(monkeypatch):
    monkeypatch.setenv("SPECSYNC_AGENT_REGION", "cn-mainland")
    for name, value in {
        "PROVIDER": "chat",
        "ENDPOINT": "http://127.0.0.1:9999/model",
        "API_KEY": "fixture-only",
        "MODEL": "local",
        "INPUT_USD_PER_MILLION": "0",
        "OUTPUT_USD_PER_MILLION": "0",
        "REGION": "overseas",
        "VERIFIED": "1",
    }.items():
        monkeypatch.setenv("SPECSYNC_AGENT_FALLBACK_" + name, value)
    assert configured_provider("fallback") is None
    monkeypatch.setenv("SPECSYNC_AGENT_FALLBACK_REGION", "cn-mainland")
    assert configured_provider("fallback").model == "local"
    monkeypatch.setenv("SPECSYNC_AGENT_FALLBACK_VERIFIED", "0")
    assert configured_provider("fallback") is None


def configure_http_model(monkeypatch, endpoint, mode):
    settings = {
        "PROVIDER": mode,
        "ENDPOINT": endpoint,
        "MODEL": "loopback-graph-model",
        "API_KEY": "dev-test-fixture",
        "INPUT_USD_PER_MILLION": "2",
        "OUTPUT_USD_PER_MILLION": "6",
        "TOOL_CALLING": "1",
    }
    for name, value in settings.items():
        monkeypatch.setenv("SPECSYNC_AGENT_" + name, value)


def graph_reply(mode, intent, *, tool_name="record_result"):
    arguments = json.dumps(intent, ensure_ascii=False)
    if mode == "responses":
        return {
            "status": "completed",
            "usage": {"input_tokens": 100, "output_tokens": 25},
            "output": [{"type": "function_call", "name": tool_name, "arguments": arguments}],
        }
    return {
        "usage": {"prompt_tokens": 100, "completion_tokens": 25},
        "choices": [
            {
                "finish_reason": "tool_calls",
                "message": {
                    "role": "assistant",
                    "tool_calls": [{"type": "function", "function": {"name": tool_name, "arguments": arguments}}],
                },
            }
        ],
    }


def model_events(task):
    return [event for execution in task["executions"] for event in execution["trace"] if event["kind"] == "model"]


@pytest.mark.parametrize(
    "mode,goal,new_name",
    [
        ("responses", "Please update the display name of A6326 to Review Jacket.", "Review Jacket"),
        ("chat", "请将 A6326 的商品名称更新为通勤夹克。", "通勤夹克"),
    ],
)
def test_http_model_runs_through_product_graph_and_formal_review(
    client, seed, db_factory, storage, monkeypatch, model_server, mode, goal, new_name
):
    endpoint, requests, state = model_server
    configure_http_model(monkeypatch, endpoint, mode)
    product_id, _ = catalog_fixture(db_factory, seed)
    state["result"] = graph_reply(mode, {"operation": "rename_product", "target": "A6326", "new_name": new_name})
    path = task_path(start(client, seed, goal))
    drain(db_factory, storage)
    review = get(client, seed.employee, path)
    assert review["status"] == "waiting_for_review" and review["execution_engine"] == "langgraph"
    assert review["result"]["graph_checkpoint_id"] and change_count(db_factory) == 1
    assert get(client, seed.employee, f"/products/{product_id}")["name"] == "Workshop Jacket"
    [request] = requests
    assert request["model"] == "loopback-graph-model"
    tools = request["tools"]
    if mode == "chat":
        tools = [tool["function"] for tool in tools]
        assert json.loads(request["messages"][1]["content"][0]["text"]) == {"goal": goal}
    else:
        assert json.loads(request["input"][0]["content"][0]["text"]) == {"goal": goal}
    [tool] = tools
    assert tool["name"] == "record_result" and "lookup" in tool["parameters"]["properties"]["operation"]["enum"]

    change_path = f"/changesets/{review['result']['change_set_id']}"
    post(client, seed.employee, change_path + "/approve", 403)
    post(client, seed.owner, change_path + "/approve", 200)
    post(client, seed.owner, change_path + "/publish", 200)
    post(client, seed.employee, path + "/resume", 200, json={"input": {}})
    drain(db_factory, storage)
    final = get(client, seed.employee, path)
    assert final["status"] == "succeeded" and final["result"]["change_status"] == "published"
    assert get(client, seed.employee, f"/products/{product_id}")["name"] == new_name
    assert len(requests) == 1 and change_count(db_factory) == 1
    [event] = model_events(final)
    assert (event["input_tokens"], event["output_tokens"], event["cost_micros"]) == (100, 25, 350)
    assert event["provider"] == mode and event["model"] == "loopback-graph-model"
    assert event["provider_attempted"] is True
    usage = get(client, seed.employee, "/agent/usage")
    assert (usage["known_input_tokens"], usage["known_output_tokens"], usage["known_total_tokens"]) == (100, 25, 125)
    assert (usage["model_calls"], usage["calls_without_usage"]) == (1, 0)
    assert final["budget"]["tokens_used"] > event["input_tokens"] + event["output_tokens"]


@pytest.mark.parametrize("failure", ["rate_limit", "timeout_status", "socket_timeout"])
def test_http_model_transient_fault_retries_with_graph_checkpoint(
    client, seed, db_factory, storage, monkeypatch, model_server, failure
):
    endpoint, requests, state = model_server
    configure_http_model(monkeypatch, endpoint, "responses")
    product_id, _ = catalog_fixture(db_factory, seed)
    state["result"] = graph_reply("responses", {"operation": "lookup", "target": "A6326"})
    hold = Event()
    if failure == "socket_timeout":
        state["hold"] = hold
        monkeypatch.setattr(provider_module, "HTTP_TIMEOUT_SECONDS", 0.3)
    else:
        state["status"] = 429 if failure == "rate_limit" else 408
    task = start(client, seed, "Please retrieve the record for A6326.")
    path = task_path(task)
    try:
        assert runtime.run_agent_once(db_factory, storage)
    finally:
        hold.set()
    initial = get(client, seed.employee, path)
    assert initial["status"] == "queued"
    assert initial["error_code"] == ("model_rate_limited" if failure == "rate_limit" else "model_timeout")
    [failed_call] = model_events(initial)
    assert "input_tokens" not in failed_call
    with db_factory.begin() as db:
        db.get(AgentTask, UUID(task["task_id"])).next_available_at = runtime.clock(db)
    state.update(status=200, hold=None)
    drain(db_factory, storage)
    final = get(client, seed.employee, path)
    assert final["status"] == "succeeded" and final["result"]["graph_checkpoint_id"]
    assert [product["product_id"] for product in final["result"]["lookup"]["items"]] == [product_id]
    assert len(requests) == 2 and change_count(db_factory) == 0


def test_graph_rejects_unapproved_http_tool_and_retains_reported_usage(
    client, seed, db_factory, storage, monkeypatch, model_server
):
    endpoint, _, state = model_server
    configure_http_model(monkeypatch, endpoint, "responses")
    product_id, _ = catalog_fixture(db_factory, seed)
    intent = {"operation": "rename_product", "target": "A6326", "new_name": "Unapproved Jacket"}
    state["result"] = graph_reply("responses", intent, tool_name="publish_changeset")
    task = start(client, seed, "Rename A6326 to Unapproved Jacket.")
    drain(db_factory, storage)
    detail = get(client, seed.employee, task_path(task))
    assert detail["status"] == "failed" and detail["error_code"] == "model_output_invalid"
    assert change_count(db_factory) == 0
    assert get(client, seed.employee, f"/products/{product_id}")["name"] == "Workshop Jacket"
    [event] = model_events(detail)
    assert event["status"] == "failed"
    assert (event["input_tokens"], event["output_tokens"], event["cost_micros"]) == (100, 25, 350)
