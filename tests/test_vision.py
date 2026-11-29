import base64
import io
import json
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
from urllib.error import HTTPError, URLError

import pytest
from specsync import vision
from specsync.vision import (
    OpenAIResponsesVisionProvider,
    TesseractVisionProvider,
    VisionInvalidImage,
    VisionInvalidResponse,
    VisionTimeout,
    VisionTransportError,
    VisionUnavailable,
)

PNG = b"\x89PNG\r\n\x1a\nfixture"
ENDPOINT = "https://vision.example.test/v1/responses"
TSV = (
    b"level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
    b"1\t1\t0\t0\t0\t0\t0\t0\t200\t100\t-1\t\n"
    b"5\t1\t1\t1\t1\t1\t20\t20\t30\t10\t80\tColor:\n"
    b"5\t1\t1\t1\t1\t2\t60\t18\t40\t14\t100\tBlue\n"
    b"5\t1\t1\t1\t2\t1\t20\t40\t20\t10\t-1\tSample\n"
)


def _response(content: dict | None = None, *, status="completed", refused=False):
    part = (
        {"type": "refusal", "refusal": "Synthetic refusal"}
        if refused
        else {
            "type": "output_text",
            "text": json.dumps(content),
        }
    )
    return json.dumps(
        {
            "status": status,
            "output": [
                {"type": "reasoning"},
                {"type": "message", "role": "assistant", "status": "completed", "content": [part]},
            ],
        }
    ).encode()


@pytest.mark.parametrize(("reader", "mode"), [("read_lines", "3"), ("read_grid_lines", "11")])
def test_tesseract_preserves_reading_order_and_normalizes_actual_geometry(monkeypatch, reader, mode):
    def run(args, **kwargs):
        assert args == ("test-local-command", "stdin", "stdout", "-l", "eng+chi_sim", "--psm", mode, "tsv")
        assert kwargs["input"] == PNG
        assert kwargs["timeout"] == 4
        return SimpleNamespace(returncode=0, stdout=TSV, stderr=b"")

    monkeypatch.setattr(vision.subprocess, "run", run)
    provider = TesseractVisionProvider(("test-local-command",), "eng+chi_sim", 4)
    first, second = getattr(provider, reader)(PNG, "image/png")
    assert provider.extraction_method == "ocr"
    assert first.text == "Color: Blue"
    assert first.bbox_xyxy == (0.1, 0.18, 0.5, 0.32)
    assert first.confidence == 0.9
    assert first.word_confidences == (0.8, 1.0)
    assert first.word_boxes == ((0.1, 0.2, 0.25, 0.3), (0.3, 0.18, 0.5, 0.32))
    assert second.text == "Sample"
    assert second.confidence is None
    assert second.word_confidences == (None,)


@pytest.mark.parametrize(
    ("problem", "expected"),
    [
        (subprocess.TimeoutExpired("synthetic command", 1), VisionTimeout),
        (FileNotFoundError("private binary path"), VisionUnavailable),
        (SimpleNamespace(returncode=1, stderr=b"private traineddata path"), VisionUnavailable),
        (SimpleNamespace(returncode=1, stderr=b"private image payload"), VisionInvalidImage),
        (SimpleNamespace(returncode=0, stdout=b"private malformed reply"), VisionInvalidResponse),
    ],
)
def test_tesseract_errors_are_typed_and_safe(monkeypatch, problem, expected):
    def run(*args, **kwargs):
        if isinstance(problem, Exception):
            raise problem
        return problem

    monkeypatch.setattr(vision.subprocess, "run", run)
    with pytest.raises(expected) as raised:
        TesseractVisionProvider().read_lines(PNG, "image/png")
    assert "private" not in str(raised.value)


def test_responses_request_is_scoped_and_returns_literal_text_only(monkeypatch):
    provider = OpenAIResponsesVisionProvider(ENDPOINT, "test-model", "fake-key", 4)

    def open_request(request, *, timeout):
        body = json.loads(request.data)
        assert request.get_method() == "POST"
        assert request.full_url == ENDPOINT
        assert request.get_header("Authorization") == "Bearer fake-key"
        assert timeout == 4
        assert body["model"] == "test-model"
        assert body["tools"] == []
        assert body["store"] is False
        assert body["text"]["format"]["strict"] is True
        assert body["text"]["format"]["schema"]["additionalProperties"] is False
        assert body["input"][0]["content"] == [
            {
                "type": "input_image",
                "image_url": "data:image/png;base64," + base64.b64encode(PNG).decode(),
                "detail": "high",
            }
        ]
        return io.BytesIO(_response({"lines": [{"text": "Color: Blue"}, {"text": "供应商货号"}]}))

    monkeypatch.setattr(provider._opener, "open", open_request)
    lines = provider.read_lines(PNG, "image/png")
    assert provider.extraction_method == "vision_ai"
    assert [line.text for line in lines] == ["Color: Blue", "供应商货号"]
    assert all(line.bbox_xyxy is None and line.confidence is None for line in lines)


@pytest.mark.parametrize(
    "body",
    [
        b"malformed",
        _response({"lines": []}, status="incomplete"),
        _response(refused=True),
        _response({"lines": [{"text": "Sample", "material": "inferred"}]}),
        _response({"lines": [{"text": "multiline\ncontent"}]}),
        _response({"lines": [{"text": ""}]}),
        _response({"lines": [{"text": "word"}] * (vision.MAX_LINES + 1)}),
        json.dumps({"status": "completed", "output": [{"type": "function_call", "name": "execute"}]}).encode(),
        b"x" * (vision.MAX_RESPONSE_BYTES + 1),
    ],
)
def test_responses_rejects_malformed_or_unsafe_output(monkeypatch, body):
    provider = OpenAIResponsesVisionProvider(ENDPOINT, "test-model")
    monkeypatch.setattr(provider._opener, "open", lambda *_args, **_kwargs: io.BytesIO(body))
    with pytest.raises(VisionInvalidResponse):
        provider.read_lines(PNG, "image/png")


def test_responses_allows_empty_transcription(monkeypatch):
    provider = OpenAIResponsesVisionProvider(ENDPOINT, "test-model")
    monkeypatch.setattr(provider._opener, "open", lambda *_args, **_kwargs: io.BytesIO(_response({"lines": []})))
    assert provider.read_lines(PNG, "image/png") == ()


@pytest.mark.parametrize(
    ("problem", "expected"),
    [
        (URLError(TimeoutError("private timeout")), VisionTimeout),
        (URLError(ConnectionError("private host")), VisionTransportError),
        (HTTPError(ENDPOINT, 429, "private error", {}, io.BytesIO()), VisionTransportError),
        (HTTPError(ENDPOINT, 503, "private error", {}, io.BytesIO()), VisionTransportError),
        (HTTPError(ENDPOINT, 401, "private error", {}, io.BytesIO()), VisionUnavailable),
        (HTTPError(ENDPOINT, 307, "private redirect", {}, io.BytesIO()), VisionInvalidResponse),
    ],
)
def test_responses_failures_are_classified_without_leaking_document_text(monkeypatch, problem, expected):
    provider = OpenAIResponsesVisionProvider(ENDPOINT, "test-model")

    def fail(*args, **kwargs):
        raise problem

    monkeypatch.setattr(provider._opener, "open", fail)
    with pytest.raises(expected) as raised:
        provider.read_lines(PNG, "image/png")
    assert "private" not in str(raised.value)


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://user:embedded-key@vision.example.test/v1/responses",
        "http://example.test/v1/responses",
        "https://vision.example.test/v1/responses?secret=abc",
        "https://vision.example.test/v1/responses#fragment",
        "https://vision.example.test:70000/v1/responses",
    ],
)
def test_responses_disallows_unprotected_or_credential_bearing_endpoints(endpoint):
    with pytest.raises(ValueError, match="vision endpoint"):
        OpenAIResponsesVisionProvider(endpoint, "test-model")


def test_invalid_image_never_reaches_client(monkeypatch):
    provider = OpenAIResponsesVisionProvider("http://127.0.0.1:8155/v1/responses", "test-model")

    def should_not_send(*args, **kwargs):
        pytest.fail("An invalid image must never reach the remote provider.")

    monkeypatch.setattr(provider._opener, "open", should_not_send)
    with pytest.raises(VisionInvalidImage):
        provider.read_lines(PNG, "image/jpeg")
    with pytest.raises(VisionInvalidImage):
        provider.read_lines(b"%PDF-1.4", "image/png")
    monkeypatch.setattr(vision, "MAX_VISION_IMAGE_BYTES", 8)
    with pytest.raises(VisionInvalidImage):
        provider.read_lines(PNG, "image/png")


def test_default_is_local_and_optional(monkeypatch):
    monkeypatch.setattr(vision.shutil, "which", lambda _: None)
    assert vision.default_vision_provider() is None
    monkeypatch.setattr(vision.shutil, "which", lambda _: "fixture-tesseract")
    assert vision.default_vision_provider().extraction_method == "ocr"


def test_responses_loopback_transport_blocks_redirects(monkeypatch):
    requests = []
    body = _response({"lines": [{"text": "Synthetic test line"}]})

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            requests.append(self.path)
            if self.path == "/redirect":
                self.send_response(307)
                self.send_header("Location", "/unexpected-target")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        listener = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        listener.start()
        try:
            monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
            monkeypatch.setenv("NO_PROXY", "")
            endpoint = f"http://127.0.0.1:{server.server_port}"
            provider = OpenAIResponsesVisionProvider(endpoint + "/fixture", "test-model")
            assert provider.read_lines(PNG, "image/png")[0].text == "Synthetic test line"
            redirect = OpenAIResponsesVisionProvider(endpoint + "/redirect", "test-model")
            with pytest.raises(VisionInvalidResponse):
                redirect.read_lines(PNG, "image/png")
            assert requests == ["/fixture", "/redirect"]
        finally:
            server.shutdown()
            listener.join(timeout=3)
