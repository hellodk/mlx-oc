#!/usr/bin/env python3
"""
End-to-end tests for the proxy's logprobs request/response rewriting.

A stub upstream stands in for mlx_lm.server: it mirrors the real server's
behaviour (logprobs on non-streaming responses only) and records what the
proxy actually sent it. The proxy runs in-process on an ephemeral port and is
driven over real HTTP, so the header/Content-Length/SSE handling is exercised
for real rather than mocked.

What must hold:
  * a client that never asked for logprobs never sees them
  * a de-streamed request still arrives as a well-formed SSE stream
  * tool calls survive the round trip
  * an upstream error is passed through untouched

Run:
  pytest tests/test_proxy_rewrite.py -q
"""

import json
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cluster" / "mlx_monitoring_bundle" / "edge" / "exporters"))

import mlx_metrics_proxy as p  # noqa: E402

MODEL = "test/model-1bit"
UPSTREAM_SEEN = []      # request bodies the stub upstream received
UPSTREAM_MODE = {"tool_calls": False, "status": 200, "split_utf8": False}


def _logprobs_block(n_top):
    """Mirror mlx_lm.server's logprobs shape."""
    toks = [("Hello", -0.1), (" world", -1.2)]
    return {
        "content": [
            {
                "id": i,
                "token": tok,
                "logprob": lp,
                "top_logprobs": [
                    {"id": i, "token": tok, "logprob": lp},
                    {"id": 99, "token": "alt", "logprob": lp - 1.0},
                ][:n_top],
            }
            for i, (tok, lp) in enumerate(toks)
        ]
    }


class StubUpstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_GET(self):
        body = json.dumps({"object": "list", "data": []}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(length)
        req = json.loads(raw or b"{}")
        UPSTREAM_SEEN.append(req)

        if UPSTREAM_MODE["status"] >= 400:
            body = json.dumps({"error": "upstream said no"}).encode()
            self.send_response(UPSTREAM_MODE["status"])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if req.get("stream"):
            # Real mlx_lm.server never puts logprobs in SSE chunks.
            # mlx_lm.server closes the connection at the end of a stream -
            # there is no Content-Length, so that close IS the framing.
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True
            if UPSTREAM_MODE.get("split_utf8"):
                chunk = {
                    "id": "chatcmpl-stub", "object": "chat.completion.chunk",
                    "created": 1, "model": MODEL,
                    "choices": [{"index": 0, "finish_reason": None,
                                 "delta": {"role": "assistant",
                                           "content": "Hello \U0001f30d"}}],
                }
                raw_sse = ("data: " + json.dumps(chunk, ensure_ascii=False) + "\n\n").encode("utf-8")
                globe_bytes = "\U0001f30d".encode("utf-8")
                split_at = raw_sse.index(globe_bytes) + 2
                self.wfile.write(raw_sse[:split_at])
                self.wfile.flush()
                time.sleep(0.01)
                self.wfile.write(raw_sse[split_at:])
                self.wfile.flush()
            else:
                for piece in ("Hello", " world"):
                    chunk = {
                        "id": "chatcmpl-stub", "object": "chat.completion.chunk",
                        "created": 1, "model": MODEL,
                        "choices": [{"index": 0, "finish_reason": None,
                                     "delta": {"role": "assistant",
                                               "content": piece}}],
                    }
                    self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                    self.wfile.flush()
            done = {
                "id": "chatcmpl-stub", "object": "chat.completion.chunk",
                "created": 1, "model": MODEL,
                "choices": [{"index": 0, "finish_reason": "stop",
                             "delta": {"role": "assistant"}}],
            }
            self.wfile.write(("data: " + json.dumps(done) + "\n\n").encode())
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return

        msg = {"role": "assistant", "content": "Hello world"}
        finish = "stop"
        if UPSTREAM_MODE["tool_calls"]:
            msg["tool_calls"] = [{
                "id": "call_1", "type": "function",
                "function": {"name": "read_file", "arguments": "{}"},
            }]
            finish = "tool_calls"
        choice = {"index": 0, "finish_reason": finish, "message": msg}
        if req.get("logprobs"):
            choice["logprobs"] = _logprobs_block(req.get("top_logprobs") or 1)
        usage = None
        if not UPSTREAM_MODE.get("no_usage"):
            usage = {"prompt_tokens": 5, "completion_tokens": 2,
                     "total_tokens": 7}
            if UPSTREAM_MODE.get("cached"):
                usage["prompt_tokens_details"] = {"cached_tokens": UPSTREAM_MODE["cached"]}
        response = {
            "id": "chatcmpl-stub", "object": "chat.completion", "created": 1,
            "model": MODEL, "system_fingerprint": "stub",
            "choices": [choice],
        }
        if usage is not None:
            response["usage"] = usage
        body = json.dumps(response).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def stack():
    """Stub upstream + proxy, both on ephemeral ports."""
    up = ThreadingHTTPServer(("127.0.0.1", 0), StubUpstream)
    threading.Thread(target=up.serve_forever, daemon=True).start()

    p.Proxy.upstream = ("127.0.0.1", up.server_address[1])
    p.Proxy.metrics_path = "/metrics"
    p.Proxy.logprobs_top = 2
    p.Proxy.stream_sample = 0.0
    p.Proxy.low_conf_threshold = 0.5
    p.Proxy.quality_sample = 1.0
    p.Proxy.opik_capture_content = False
    p.Proxy.strict_model = False
    p._MODEL_NAME = MODEL

    proxy = ThreadingHTTPServer(("127.0.0.1", 0), p.Proxy)
    threading.Thread(target=proxy.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{proxy.server_address[1]}"
    yield base
    proxy.shutdown()
    up.shutdown()


def post(base, payload, timeout=10, trace=False):
    headers = {"Content-Type": "application/json"}
    if not trace:
        headers["X-Mlx-Trace"] = "0"
    req = urllib.request.Request(
        base + "/v1/chat/completions",
        data=json.dumps(payload).encode(),
        headers=headers,
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, r.headers, r.read()


def metrics(base):
    with urllib.request.urlopen(base + "/metrics", timeout=10) as r:
        return r.read().decode()


def series(text, name):
    """Sum of every sample of `name` in a Prometheus text exposition."""
    total = 0.0
    for line in text.splitlines():
        if line.startswith("#") or " " not in line:
            continue
        head, _, value = line.rpartition(" ")
        if head.split("{", 1)[0] == name:
            total += float(value)
    return total


@pytest.fixture(autouse=True)
def reset():
    UPSTREAM_SEEN.clear()
    UPSTREAM_MODE.update(tool_calls=False, status=200, cached=0, split_utf8=False,
                         no_usage=False)
    p.Proxy.stream_sample = 0.0
    p.Proxy.quality_sample = 1.0
    p.Proxy.opik_capture_content = False
    p.Proxy.logprobs_top = 2


# -- injection on non-streaming requests -----------------------------------
def test_non_streaming_request_gets_logprobs_injected_and_stripped(stack):
    before = series(metrics(stack), "mlx_confidence_scored_total")
    status, headers, body = post(stack, {
        "model": MODEL, "messages": [{"role": "user", "content": "hi"}],
    })
    assert status == 200
    # upstream was asked for logprobs...
    assert UPSTREAM_SEEN[-1]["logprobs"] is True
    assert UPSTREAM_SEEN[-1]["top_logprobs"] == 2
    # ...but the client never sees them
    obj = json.loads(body)
    assert "logprobs" not in obj["choices"][0]
    assert obj["choices"][0]["message"]["content"] == "Hello world"
    # Content-Length must match the rewritten body, not the upstream one
    assert int(headers["Content-Length"]) == len(body)
    # and the request was scored
    after = metrics(stack)
    assert series(after, "mlx_confidence_scored_total") == before + 1
    assert 'source="injected"' in after
    assert series(after, "mlx_output_perplexity") > 1.0


def test_client_requested_logprobs_are_passed_through(stack):
    status, _, body = post(stack, {
        "model": MODEL, "messages": [{"role": "user", "content": "hi"}],
        "logprobs": True, "top_logprobs": 2,
    })
    assert status == 200
    obj = json.loads(body)
    # the caller asked, so the caller keeps them
    assert "logprobs" in obj["choices"][0]
    assert 'source="client"' in metrics(stack)


def test_injection_can_be_disabled(stack):
    p.Proxy.logprobs_top = 0
    status, _, body = post(stack, {
        "model": MODEL, "messages": [{"role": "user", "content": "hi"}],
    })
    assert status == 200
    assert "logprobs" not in UPSTREAM_SEEN[-1]
    assert "logprobs" not in json.loads(body)["choices"][0]


def test_tool_calls_survive_the_strip(stack):
    UPSTREAM_MODE["tool_calls"] = True
    status, _, body = post(stack, {
        "model": MODEL, "messages": [{"role": "user", "content": "hi"}],
    })
    obj = json.loads(body)
    assert obj["choices"][0]["message"]["tool_calls"][0]["id"] == "call_1"
    assert obj["choices"][0]["finish_reason"] == "tool_calls"
    assert "logprobs" not in obj["choices"][0]


def test_upstream_error_is_passed_through_untouched(stack):
    UPSTREAM_MODE["status"] = 503
    with pytest.raises(urllib.error.HTTPError) as exc:
        post(stack, {"model": MODEL,
                     "messages": [{"role": "user", "content": "hi"}]})
    assert exc.value.code == 503
    assert json.loads(exc.value.read())["error"] == "upstream said no"


# -- streaming -------------------------------------------------------------
def test_streaming_is_untouched_when_sampling_is_off(stack):
    status, headers, body = post(stack, {
        "model": MODEL, "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    })
    assert status == 200
    assert headers["Content-Type"].startswith("text/event-stream")
    # upstream still got stream=true and no logprobs
    assert UPSTREAM_SEEN[-1]["stream"] is True
    assert "logprobs" not in UPSTREAM_SEEN[-1]
    assert body.count(b"data: ") == 4        # 2 content + 1 final + [DONE]
    assert body.endswith(b"data: [DONE]\n\n")


def test_destreamed_request_still_looks_like_a_stream(stack):
    p.Proxy.stream_sample = 1.0
    before = series(metrics(stack), "mlx_confidence_scored_total")
    status, headers, body = post(stack, {
        "model": MODEL, "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    })
    assert status == 200
    assert headers["Content-Type"].startswith("text/event-stream")
    assert "Content-Length" not in headers
    # upstream saw a non-streaming request with logprobs
    assert UPSTREAM_SEEN[-1]["stream"] is False
    assert UPSTREAM_SEEN[-1]["logprobs"] is True
    # the client still got a parseable stream with the same content
    parser = p._StreamParser()
    parser.feed(body.decode())
    assert parser.content == "Hello world"
    assert parser.finish_reason == "stop"
    assert body.endswith(b"data: [DONE]\n\n")
    # and it was scored
    after = metrics(stack)
    assert series(after, "mlx_confidence_scored_total") == before + 1
    assert 'source="destreamed"' in after


def test_destreamed_tool_calls_reach_the_client(stack):
    p.Proxy.stream_sample = 1.0
    UPSTREAM_MODE["tool_calls"] = True
    status, _, body = post(stack, {
        "model": MODEL, "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    })
    assert status == 200
    parser = p._StreamParser()
    parser.feed(body.decode())
    assert parser.tool_calls == 1
    assert parser.finish_reason == "tool_calls"


def test_destreaming_does_not_record_a_ttft(stack):
    """A de-streamed request has no first-token moment - it must not fake one."""
    p.Proxy.stream_sample = 1.0
    before = series(metrics(stack), "mlx_ttft_seconds_count")
    post(stack, {"model": MODEL, "stream": True,
                 "messages": [{"role": "user", "content": "hi"}]})
    assert series(metrics(stack), "mlx_ttft_seconds_count") == before


# -- non-completion requests must not pollute completion metrics -----------
def test_model_list_is_not_counted_as_a_completion(stack):
    """
    GET /v1/models is proxied, not generated. A client polling it must not
    inflate the request counter, add an 'unknown' finish_reason, or push a
    near-zero sample into the TTFT/generation histograms the latency alerts
    read percentiles from.
    """
    before = metrics(stack)
    watched = ("mlx_requests_total", "mlx_finish_reason_total",
               "mlx_ttft_seconds_count", "mlx_generation_seconds_count",
               "mlx_tokens_prompt_total", "mlx_tokens_completion_total")
    baseline = {name: series(before, name) for name in watched}

    with urllib.request.urlopen(stack + "/v1/models", timeout=10) as r:
        assert r.status == 200

    after = metrics(stack)
    for name in watched:
        assert series(after, name) == baseline[name], name


def test_chat_completions_still_count(stack):
    """The guard above must not have silenced real completions."""
    before = series(metrics(stack), "mlx_requests_total")
    post(stack, {"model": MODEL,
                 "messages": [{"role": "user", "content": "hi"}]})
    assert series(metrics(stack), "mlx_requests_total") == before + 1


def test_cached_tokens_are_counted(stack):
    """usage.prompt_tokens_details.cached_tokens drives mlx_prompt_cached_tokens_total."""
    before = series(metrics(stack), "mlx_prompt_cached_tokens_total")
    UPSTREAM_SEEN.clear()
    UPSTREAM_MODE["cached"] = 42
    post(stack, {"model": MODEL,
                 "messages": [{"role": "user", "content": "cache me"}]})
    after = series(metrics(stack), "mlx_prompt_cached_tokens_total")
    assert after == before + 42


def test_queue_wait_histogram_is_recorded_for_chat(stack):
    """Chat completions advance mlx_queue_wait_seconds (count + sum present)."""
    before = series(metrics(stack), "mlx_queue_wait_seconds_count")
    post(stack, {"model": MODEL,
                 "messages": [{"role": "user", "content": "queue me"}]})
    text = metrics(stack)
    assert series(text, "mlx_queue_wait_seconds_count") == before + 1
    assert series(text, "mlx_queue_wait_seconds_sum") >= 0


def test_queue_wait_histogram_ignores_model_list(stack):
    """Non-completion requests must not advance the queue-wait histogram."""
    before = series(metrics(stack), "mlx_queue_wait_seconds_count")
    with urllib.request.urlopen(stack + "/v1/models", timeout=10) as r:
        assert r.status == 200
    assert series(metrics(stack), "mlx_queue_wait_seconds_count") == before


def test_query_string_routing_metrics_and_chat_completions(stack):
    """Query strings on /metrics and /v1/chat/completions still route accurately."""
    with urllib.request.urlopen(stack + "/metrics?foo=1", timeout=10) as r:
        assert r.status == 200
        assert "mlx_requests_total" in r.read().decode()

    before = series(metrics(stack), "mlx_requests_total")
    req = urllib.request.Request(
        stack + "/v1/chat/completions?foo=bar",
        data=json.dumps({
            "model": MODEL,
            "messages": [{"role": "user", "content": "hi"}],
        }).encode(),
        headers={"Content-Type": "application/json", "X-Mlx-Trace": "0"},
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        assert r.status == 200
    assert series(metrics(stack), "mlx_requests_total") == before + 1


def test_malformed_content_length_returns_400(stack):
    """Non-integer or negative Content-Length must fail with HTTP 400."""
    parsed = urlsplit(stack)
    for bad_len in ("not-an-int", "-5"):
        with socket.create_connection((parsed.hostname, parsed.port), timeout=5) as sock:
            raw_req = (
                f"POST /v1/chat/completions HTTP/1.1\r\n"
                f"Host: {parsed.netloc}\r\n"
                f"Content-Length: {bad_len}\r\n"
                f"Connection: close\r\n\r\n"
            ).encode()
            sock.sendall(raw_req)
            resp = b""
            while True:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                resp += chunk
        text = resp.decode("utf-8", "replace")
        assert text.startswith("HTTP/1.1 400") or text.startswith("HTTP/1.0 400")
        assert "invalid Content-Length" in text


def test_non_dict_json_body_returns_400(stack):
    """Non-object JSON payload on chat/completions must fail with HTTP 400."""
    req = urllib.request.Request(
        stack + "/v1/chat/completions",
        data=json.dumps([1, 2, 3]).encode(),
        headers={"Content-Type": "application/json", "X-Mlx-Trace": "0"},
    )
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=10)
    assert exc.value.code == 400


def test_stream_parser_reasoning_null_usage_and_indexed_tool_calls():
    """Verify _StreamParser merges split tool_calls by index and handles null usage."""
    parser = p._StreamParser()
    chunks = [
        {"choices": [{"index": 0, "finish_reason": None,
                      "delta": {"reasoning_content": "step one"}}],
         "usage": None},
        {"choices": [{"index": 0, "finish_reason": None,
                      "delta": {"tool_calls": [{"index": 0, "id": "call_0",
                                                "type": "function",
                                                "function": {"name": "get_"}}]}}]},
        {"choices": [{"index": 0, "finish_reason": None,
                      "delta": {"tool_calls": [{"index": 0,
                                                "function": {"name": "weather"}}]}}]},
        {"choices": [{"index": 0, "finish_reason": "tool_calls",
                      "delta": {"content": "done",
                                "tool_calls": [{"index": 1, "id": "call_1",
                                                "type": "function",
                                                "function": {"name": "search"}}]}}],
         "usage": None},
    ]
    sse = "".join("data: " + json.dumps(c) + "\n\n" for c in chunks) + "data: [DONE]\n\n"
    parser.feed(sse)

    assert parser.reasoning == "step one"
    assert parser.content == "done"
    assert parser.tool_calls == 2
    assert [t["name"] for t in parser.tools] == ["get_weather", "search"]
    assert parser.completion_tokens() >= 3


def test_strict_model_still_caps_cardinality():
    """Enabling strict_model must NOT bypass _max_model_labels cardinality cap."""
    orig_strict = p.Proxy.strict_model
    orig_max = p.Proxy._max_model_labels
    orig_seen = set(p.Proxy._seen_models)
    try:
        p.Proxy.strict_model = True
        p.Proxy._max_model_labels = 2
        p.Proxy._seen_models.clear()
        assert p.Proxy._bound_model_label("unseen-1") == "unseen-1"
        assert p.Proxy._bound_model_label("unseen-2") == "unseen-2"
        assert p.Proxy._bound_model_label("unseen-3") == "other"
    finally:
        p.Proxy.strict_model = orig_strict
        p.Proxy._max_model_labels = orig_max
        p.Proxy._seen_models.clear()
        p.Proxy._seen_models.update(orig_seen)


def test_streaming_multibyte_utf8_split_across_chunks(stack):
    """Streaming UTF-8 split mid-codepoint must decode cleanly without replacement chars."""
    before = series(metrics(stack), "mlx_requests_total")
    UPSTREAM_MODE["split_utf8"] = True
    status, _, body = post(stack, {
        "model": MODEL,
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    })
    assert status == 200
    decoded = body.decode("utf-8")
    assert "Hello \U0001f30d" in decoded
    assert "\ufffd" not in decoded
    assert series(metrics(stack), "mlx_requests_total") == before + 1


def test_post_metrics_405_transfer_encoding_400_and_cors_headers(stack):
    """POST /metrics returns 405, Transfer-Encoding returns 400, and OPTIONS allows X-Mlx-Trace."""
    req_post_metrics = urllib.request.Request(
        stack + "/metrics",
        data=b"hello",
        method="POST",
    )
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req_post_metrics, timeout=10)
    assert exc.value.code == 405

    parsed = urlsplit(stack)
    with socket.create_connection((parsed.hostname, parsed.port), timeout=5) as sock:
        raw_req = (
            f"POST /v1/chat/completions HTTP/1.1\r\n"
            f"Host: {parsed.netloc}\r\n"
            f"Transfer-Encoding: chunked\r\n"
            f"Connection: close\r\n\r\n"
        ).encode()
        sock.sendall(raw_req)
        resp = b""
        while True:
            chunk = sock.recv(4096)
            if not chunk:
                break
            resp += chunk
    text = resp.decode("utf-8", "replace")
    assert text.startswith("HTTP/1.1 400") or text.startswith("HTTP/1.0 400")
    assert "Transfer-Encoding" in text

    req_opt = urllib.request.Request(
        stack + "/v1/chat/completions",
        method="OPTIONS",
    )
    with urllib.request.urlopen(req_opt, timeout=10) as r:
        assert r.status == 204
        allow_hdrs = r.headers.get("Access-Control-Allow-Headers", "")
        assert "X-Mlx-Trace" in allow_hdrs
        assert "X-Mlx-Eval" in allow_hdrs


def test_entropy_tail_confidence_hist_eval_isolation_and_high_ppl(stack):
    """Verify histograms, tail-aware entropy, high-PPL counter, and X-Mlx-Eval gauge isolation."""
    # Trigger a baseline chat completion to establish live quality gauges.
    status, _, _ = post(stack, {
        "model": MODEL,
        "messages": [{"role": "user", "content": "baseline"}],
    })
    assert status == 200
    snap_before = metrics(stack)
    assert "mlx_token_confidence_histogram_count" in snap_before
    assert "mlx_token_margin_histogram_count" in snap_before
    assert series(snap_before, "mlx_token_topk_mass_mean") > 0.0
    assert series(snap_before, "mlx_token_entropy_tail_nats") >= series(
        snap_before, "mlx_token_entropy_nats"
    )
    scored_before = series(snap_before, "mlx_confidence_scored_total")
    ppl_before = series(snap_before, "mlx_output_perplexity")

    # Send an eval-tagged request; kind="eval" must increment mlx_requests_total{kind="eval"}
    # without overwriting live production quality gauges or firing high-PPL counters.
    req = urllib.request.Request(
        stack + "/v1/chat/completions",
        data=json.dumps({
            "model": MODEL,
            "messages": [{"role": "user", "content": "eval check"}],
        }).encode(),
        headers={
            "Content-Type": "application/json",
            "X-Mlx-Trace": "0",
            "X-Mlx-Eval": "1",
        },
    )
    with urllib.request.urlopen(req, timeout=10) as r:
        assert r.status == 200
        resp_obj = json.loads(r.read())
        assert "logprobs" not in resp_obj["choices"][0]

    snap_after = metrics(stack)
    assert 'kind="eval"' in snap_after
    assert series(snap_after, "mlx_confidence_scored_total") == scored_before
    assert series(snap_after, "mlx_output_perplexity") == ppl_before
    assert "mlx_high_perplexity_responses_total" in snap_after


class FakeOpik:
    """Captures trace/span payloads without sending anything off-host."""

    def __init__(self, store):
        self.store = store

    def trace(self, **kwargs):
        self.store.setdefault("trace", []).append(kwargs)
        return self

    def span(self, **kwargs):
        self.store.setdefault("span", []).append(kwargs)
        return self

    def update(self, **kwargs):
        self.store.setdefault("update", []).append(kwargs)

    def end(self, **kwargs):
        pass

    def log_feedback_score(self, *args, **kwargs):
        pass


def _opik_post(stack, monkeypatch, content):
    store = {}
    monkeypatch.setattr(p, "_OPIK", FakeOpik(store))
    status, _, _ = post(stack, {
        "model": MODEL,
        "messages": [{"role": "user", "content": content}],
    }, trace=True)
    assert status == 200
    return store


def test_opik_payload_is_redacted_by_default(stack, monkeypatch):
    store = _opik_post(stack, monkeypatch, "secret prompt value")
    assert p.Proxy.opik_capture_content is False
    assert "secret prompt value" not in json.dumps(store.get("trace", []))
    assert "secret prompt value" not in json.dumps(store.get("span", []))
    assert "secret prompt value" not in json.dumps(store.get("update", []))
    assert store["trace"][0]["input"]["messages"][0]["content"] == "[redacted]"


def test_opik_content_capture_is_opt_in(stack, monkeypatch):
    p.Proxy.opik_capture_content = True
    store = _opik_post(stack, monkeypatch, "secret prompt value")
    assert "secret prompt value" in json.dumps(store["trace"][0]["input"])


def test_token_count_fallback_has_a_counter(stack, monkeypatch):
    before = series(metrics(stack), "mlx_token_count_fallback_total")
    UPSTREAM_MODE["no_usage"] = True
    monkeypatch.setattr(p, "_get_tokenizer_for_model", lambda *a, **k: None)
    monkeypatch.setattr(p, "_get_chat_template_for_model", lambda *a, **k: None)
    status, _, _ = post(stack, {
        "model": MODEL, "messages": [{"role": "user", "content": "hi"}],
    })
    assert status == 200
    assert series(metrics(stack), "mlx_token_count_fallback_total") > before


def test_proxy_rejections_have_a_reason_counter(stack):
    before = series(metrics(stack), "mlx_proxy_reject_total")
    req = urllib.request.Request(
        stack + "/v1/chat/completions",
        data=b"{not json",
        headers={"Content-Type": "application/json", "X-Mlx-Trace": "0"},
    )
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=10)
    assert exc.value.code == 400
    after = metrics(stack)
    assert series(after, "mlx_proxy_reject_total") > before
    assert 'reason="invalid_request_error"' in after


def test_proxy_exposes_last_request_timestamp(stack):
    post(stack, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]})
    assert series(metrics(stack), "mlx_proxy_last_request_timestamp_seconds") > 0


def test_real_scrape_output_and_remote_write_rendering(stack, tmp_path, monkeypatch):
    """Scrape the live proxy over HTTP and render its vmagent remote_write path."""
    import sys
    import yaml

    from prometheus_client.parser import text_string_to_metric_families

    edge_dir = Path(__file__).resolve().parents[1] / "cluster" / "mlx_monitoring_bundle" / "edge"
    sys.path.insert(0, str(edge_dir))
    import mlx_monitoring_bundle as mb

    post(stack, {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]})
    text = metrics(stack)
    assert "mlx_requests_total" in text
    assert "mlx_proxy_last_request_timestamp_seconds" in text
    families = {m.name for m in text_string_to_metric_families(text)}
    assert "mlx_proxy_last_request_timestamp_seconds" in families

    host, port = stack.rsplit(":", 1)
    bundle = mb.Bundle({
        "MLX_DEVICE_ID": "mac-a",
        "CENTRAL_VICTORIA_METRICS": "127.0.0.1:8428",
        "PROXY_LISTEN": f"{host}:{port}",
        "VMAGENT_REMOTE_WRITE_URL": "http://127.0.0.1:8428/api/v1/write",
        "LOG_DIR": str(tmp_path / "logs"),
        "PID_DIR": str(tmp_path / "pids"),
        "EXPORTER_LOG_DIR": str(tmp_path / "logs"),
    })
    bundle.vmagent_config_rendered = tmp_path / "vmagent.yml"
    assert bundle._render_vmagent_config() is True
    rendered = yaml.safe_load(bundle.vmagent_config_rendered.read_text(encoding="utf8"))
    proxy_job = next(j for j in rendered["scrape_configs"] if j["job_name"] == "mlx-proxy")
    assert proxy_job["static_configs"][0]["targets"] == [f"{host}:{port}"]

    cmds = []
    monkeypatch.setattr(
        bundle, "_spawn_process",
        lambda name, cmd, **_kw: cmds.append(cmd) or 12345,
    )
    bundle.start_vmagent()
    assert "http://127.0.0.1:8428/api/v1/write" in cmds[0]
