from __future__ import annotations

import dataclasses
import socket

import pytest
import requests

from pixiv_novel_sync.ai.models import AIProviderConfig
from pixiv_novel_sync.ai.providers import AIProviderError, AnthropicProvider, OpenAICompatibleProvider


@pytest.fixture(autouse=True)
def isolate_provider_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    def fixed_public_ipv4(_host, port, *_args, **_kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", port))]

    monkeypatch.setattr("pixiv_novel_sync.ai.providers.socket.getaddrinfo", fixed_public_ipv4)


class FakeResponse:
    def __init__(self, status_code: int, payload: dict | None = None, text: str = "", lines: list[str] | None = None) -> None:
        self.status_code = status_code
        self._payload = payload or {}
        self.text = text
        self.lines = lines or []
        self.encoding = "utf-8"
        self.closed = False
        self.content_reads = 0

    @property
    def content(self):
        self.content_reads += 1
        return self.text.encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()
        return False

    def close(self):
        self.closed = True

    def iter_lines(self, decode_unicode: bool = False):
        return iter(self.lines)

    def iter_content(self, chunk_size=None):
        # Mirror a streaming body: the providers now decode bytes incrementally
        # via iter_content (correct multi-byte UTF-8 handling) instead of iter_lines.
        body = "\n".join(self.lines)
        if body:
            yield body.encode("utf-8")

    def json(self):
        return self._payload


def make_config(provider_type: str, max_retries: int = 3) -> AIProviderConfig:
    return AIProviderConfig(
        id=1,
        name="provider",
        provider_type=provider_type,
        base_url="https://example.com/v1" if provider_type != "anthropic" else "https://example.com",
        api_key="key",
        default_model="model-a",
        timeout_seconds=1,
        max_retries=max_retries,
        stream_enabled=True,
    )


def test_post_forces_streaming_transport_and_buffers_non_stream_response(monkeypatch):
    calls: list[dict] = []
    fake_response = FakeResponse(200, {"ok": True})

    def fake_post(*_args, **kwargs):
        calls.append(kwargs)
        return fake_response

    monkeypatch.setattr("pixiv_novel_sync.ai.providers.requests.sessions.Session.post", fake_post)
    provider = OpenAICompatibleProvider(make_config("openai_compatible"))
    try:
        response = provider._post("https://example.com/v1/messages", json={"test": True})
    finally:
        provider.close()

    assert response is fake_response
    assert calls[0]["stream"] is True
    # 非流式回退经 iter_content 限读物化（不再用 .content 一次性整读），
    # 物化结果填回 _content 供后续 json()/text 复用。
    assert getattr(fake_response, "_content_consumed", False) is True
    assert getattr(fake_response, "_content", b"") is not None


def test_post_keeps_streaming_response_body_lazy(monkeypatch):
    calls: list[dict] = []
    fake_response = FakeResponse(200, lines=['data: {"ok":true}'])

    def fake_post(*_args, **kwargs):
        calls.append(kwargs)
        return fake_response

    monkeypatch.setattr("pixiv_novel_sync.ai.providers.requests.sessions.Session.post", fake_post)
    provider = OpenAICompatibleProvider(make_config("openai_compatible"))
    try:
        response = provider._post("https://example.com/v1/messages", json={"test": True}, stream=True)
    finally:
        provider.close()

    assert response is fake_response
    assert calls[0]["stream"] is True
    assert fake_response.content_reads == 0


def test_post_remains_request_compatibility_wrapper(monkeypatch):
    provider = OpenAICompatibleProvider(make_config("openai_compatible"))
    response = FakeResponse(200, {"ok": True})
    calls: list[tuple[str, str, dict]] = []

    def fake_request(method: str, url: str, **kwargs):
        calls.append((method, url, kwargs))
        return response

    monkeypatch.setattr(provider, "_request", fake_request)
    try:
        result = provider._post(
            "https://example.com/v1/messages",
            json={"test": True},
        )
    finally:
        provider.close()

    assert result is response
    assert calls == [
        (
            "POST",
            "https://example.com/v1/messages",
            {"json": {"test": True}},
        )
    ]


def test_openai_stream_fallback_uses_single_non_stream_attempt(monkeypatch):
    calls: list[dict] = []

    def fake_post(*_args, **kwargs):
        calls.append(kwargs)
        if len(calls) <= 3:
            return FakeResponse(503, text="bad gateway")
        return FakeResponse(200, {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})

    monkeypatch.setattr("pixiv_novel_sync.ai.providers.requests.sessions.Session.post", fake_post)
    monkeypatch.setattr("pixiv_novel_sync.ai.providers._sleep_before_retry", lambda *_: None)

    provider = OpenAICompatibleProvider(make_config("openai_compatible"))
    chunks = list(provider.stream_generate(
        [{"role": "user", "content": "hello"}],
        model="model-a",
        temperature=0.7,
        top_p=0.9,
        max_tokens=100,
    ))

    assert len(calls) == 5
    assert all(call["allow_redirects"] is False for call in calls)
    assert calls[-1]["json"]["stream"] is False
    assert [chunk.type for chunk in chunks] == ["progress", "progress", "progress", "progress", "delta", "done"]
    assert [chunk.data["phase"] for chunk in chunks[:4] if chunk.data] == ["retry", "retry", "retry", "fallback"]
    assert chunks[0].data and chunks[0].data["provider"] == "openai_compatible"
    assert chunks[4].text == "ok"


def test_openai_empty_stream_falls_back_to_non_stream(monkeypatch):
    calls: list[dict] = []

    def fake_post(*_args, **kwargs):
        calls.append(kwargs)
        if kwargs["json"].get("stream"):
            return FakeResponse(200, lines=['data: {"choices":[{"delta":{}}]}', 'data: [DONE]'])
        return FakeResponse(200, {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})

    monkeypatch.setattr("pixiv_novel_sync.ai.providers.requests.sessions.Session.post", fake_post)

    provider = OpenAICompatibleProvider(make_config("openai_compatible"))
    chunks = list(provider.stream_generate(
        [{"role": "user", "content": "hello"}],
        model="model-a",
        temperature=0.7,
        top_p=0.9,
        max_tokens=100,
    ))

    assert len(calls) == 2
    assert all(call["allow_redirects"] is False for call in calls)
    assert calls[-1]["json"]["stream"] is False
    assert [chunk.type for chunk in chunks] == ["progress", "delta", "done"]
    assert chunks[0].data and chunks[0].data["phase"] == "fallback"
    assert chunks[1].text == "ok"


def test_anthropic_stream_fallback_uses_single_non_stream_attempt(monkeypatch):
    calls: list[dict] = []

    def fake_post(*_args, **kwargs):
        calls.append(kwargs)
        if len(calls) <= 3:
            return FakeResponse(503, text="bad gateway")
        return FakeResponse(200, {"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn"})

    monkeypatch.setattr("pixiv_novel_sync.ai.providers.requests.sessions.Session.post", fake_post)
    monkeypatch.setattr("pixiv_novel_sync.ai.providers._sleep_before_retry", lambda *_: None)

    provider = AnthropicProvider(make_config("anthropic"))
    chunks = list(provider.stream_generate(
        [{"role": "user", "content": "hello"}],
        model="model-a",
        temperature=0.7,
        top_p=0.9,
        max_tokens=100,
    ))

    assert len(calls) == 5
    assert all(call["allow_redirects"] is False for call in calls)
    assert calls[-1]["json"]["stream"] is False
    assert [chunk.type for chunk in chunks] == ["progress", "progress", "progress", "progress", "delta", "done"]
    assert [chunk.data["phase"] for chunk in chunks[:4] if chunk.data] == ["retry", "retry", "retry", "fallback"]
    assert chunks[0].data and chunks[0].data["provider"] == "anthropic"
    assert chunks[4].text == "ok"


def test_anthropic_base_url_ending_with_v1_does_not_double_prefix():
    """T1-08：base_url 已以 /v1 结尾时，不能再拼出 /v1/v1/messages。

    回归：旧代码用 `endswith("\\v1")`（垂直制表符字面量），任何真实 URL 都判不中，
    自建网关的 /v1 base_url 一律被重复拼成 /v1/v1。
    """
    config = dataclasses.replace(make_config("anthropic"), base_url="https://example.com/v1")
    provider = AnthropicProvider(config)
    try:
        assert provider._resolve_api_path("/messages") == "https://example.com/v1/messages"
        assert provider._model_discovery_request()[0] == "https://example.com/v1/models"
    finally:
        provider.close()


def test_anthropic_empty_stream_falls_back_to_non_stream(monkeypatch):
    calls: list[dict] = []

    def fake_post(*_args, **kwargs):
        calls.append(kwargs)
        if kwargs["json"].get("stream"):
            return FakeResponse(200, lines=['data: {"type":"message_start"}', 'data: {"type":"message_stop"}'])
        return FakeResponse(200, {"content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn"})

    monkeypatch.setattr("pixiv_novel_sync.ai.providers.requests.sessions.Session.post", fake_post)

    provider = AnthropicProvider(make_config("anthropic"))
    chunks = list(provider.stream_generate(
        [{"role": "user", "content": "hello"}],
        model="model-a",
        temperature=0.7,
        top_p=0.9,
        max_tokens=100,
    ))

    assert len(calls) == 2
    assert all(call["allow_redirects"] is False for call in calls)
    assert calls[-1]["json"]["stream"] is False
    assert [chunk.type for chunk in chunks] == ["progress", "delta", "done"]
    assert chunks[0].data and chunks[0].data["phase"] == "fallback"
    assert chunks[1].text == "ok"


class _PartialThenError:
    """Stream that delivers one delta then drops the connection mid-stream."""

    status_code = 200
    text = ""
    encoding = "utf-8"

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def iter_content(self, chunk_size=None):
        yield b'data: {"choices":[{"delta":{"content":"hello"}}]}\n'
        raise requests.ConnectionError("connection dropped")


def test_openai_no_retry_after_partial_output(monkeypatch):
    """Once partial text has been streamed, a mid-stream failure must NOT retry
    (retrying re-sends the prompt and duplicates the saved output)."""
    calls: list[dict] = []

    def fake_post(*_args, **kwargs):
        calls.append(kwargs)
        return _PartialThenError()

    monkeypatch.setattr("pixiv_novel_sync.ai.providers.requests.sessions.Session.post", fake_post)
    monkeypatch.setattr("time.sleep", lambda _seconds: None)

    provider = OpenAICompatibleProvider(make_config("openai_compatible"))
    chunks = []
    with pytest.raises(AIProviderError):
        for chunk in provider.stream_generate(
            [{"role": "user", "content": "hi"}],
            model="model-a", temperature=0.7, top_p=0.9, max_tokens=100,
        ):
            chunks.append(chunk)

    # exactly one request (no retry after partial), and the single delta was delivered once
    assert len(calls) == 1
    assert calls[0]["allow_redirects"] is False
    assert [c.type for c in chunks] == ["delta"]
    assert chunks[0].text == "hello"


def test_openai_non_stream_reresolves_every_attempt(monkeypatch):
    resolutions: list[str] = []
    calls: list[dict] = []

    def resolve_public(host, port, *_args, **_kwargs):
        resolutions.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", port))]

    def fake_post(*_args, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return FakeResponse(503, text="bad gateway")
        return FakeResponse(200, {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})

    monkeypatch.setattr("pixiv_novel_sync.ai.providers.socket.getaddrinfo", resolve_public)
    monkeypatch.setattr("pixiv_novel_sync.ai.providers.requests.sessions.Session.post", fake_post)
    monkeypatch.setattr("pixiv_novel_sync.ai.providers._sleep_before_retry", lambda *_: None)

    config = make_config("openai_compatible", max_retries=1)
    config.stream_enabled = False
    provider = OpenAICompatibleProvider(config)
    chunks = list(provider.stream_generate(
        [{"role": "user", "content": "hello"}],
        model="model-a",
        temperature=0.7,
        top_p=0.9,
        max_tokens=100,
    ))

    assert len(calls) == 2
    assert resolutions == ["example.com", "example.com"]
    assert [chunk.type for chunk in chunks] == ["delta", "done"]


@pytest.mark.parametrize(
    ("provider_type", "status_code"),
    [("openai_compatible", 302), ("anthropic", 307)],
)
def test_provider_rejects_redirect_without_second_request(monkeypatch, provider_type, status_code):
    calls: list[dict] = []

    def fake_post(*_args, **kwargs):
        calls.append(kwargs)
        return FakeResponse(status_code, text="redirect")

    monkeypatch.setattr("pixiv_novel_sync.ai.providers.requests.sessions.Session.post", fake_post)

    config = make_config(provider_type, max_retries=0)
    config.stream_enabled = provider_type == "anthropic"
    provider = OpenAICompatibleProvider(config) if provider_type == "openai_compatible" else AnthropicProvider(config)

    with pytest.raises(AIProviderError, match="重定向"):
        list(provider.stream_generate(
            [{"role": "user", "content": "hello"}],
            model="model-a",
            temperature=0.7,
            top_p=0.9,
            max_tokens=100,
        ))

    assert len(calls) == 1
    assert calls[0]["allow_redirects"] is False


def test_openai_empty_stream_fallback_respects_zero_max_retries(monkeypatch):
    """max_retries=0 时空流 fallback 只允许一次非流式尝试。"""
    calls: list[dict] = []

    def fake_post(*_args, **kwargs):
        calls.append(kwargs)
        if kwargs["json"].get("stream"):
            return FakeResponse(200, lines=['data: {"choices":[{"delta":{}}]}', 'data: [DONE]'])
        return FakeResponse(503, text="unavailable")

    monkeypatch.setattr("pixiv_novel_sync.ai.providers.requests.sessions.Session.post", fake_post)
    monkeypatch.setattr("time.sleep", lambda _seconds: None)

    provider = OpenAICompatibleProvider(make_config("openai_compatible", max_retries=0))
    with pytest.raises(AIProviderError):
        list(provider.stream_generate(
            [{"role": "user", "content": "hello"}],
            model="model-a",
            temperature=0.7,
            top_p=0.9,
            max_tokens=100,
        ))

    # 1 次流式 + 1 次非流式 fallback，绝不再重试
    assert len(calls) == 2
    assert calls[-1]["json"]["stream"] is False


def test_anthropic_empty_stream_fallback_respects_zero_max_retries(monkeypatch):
    calls: list[dict] = []

    def fake_post(*_args, **kwargs):
        calls.append(kwargs)
        if kwargs["json"].get("stream"):
            return FakeResponse(200, lines=['data: {"type":"message_start"}', 'data: {"type":"message_stop"}'])
        return FakeResponse(503, text="unavailable")

    monkeypatch.setattr("pixiv_novel_sync.ai.providers.requests.sessions.Session.post", fake_post)
    monkeypatch.setattr("time.sleep", lambda _seconds: None)

    provider = AnthropicProvider(make_config("anthropic", max_retries=0))
    with pytest.raises(AIProviderError):
        list(provider.stream_generate(
            [{"role": "user", "content": "hello"}],
            model="model-a",
            temperature=0.7,
            top_p=0.9,
            max_tokens=100,
        ))

    assert len(calls) == 2
    assert calls[-1]["json"]["stream"] is False


def test_anthropic_non_stream_default_respects_config_max_retries(monkeypatch):
    """Anthropic 非流式默认重试与 OpenAI 统一为 max(0, config)，不再强制最少 3 次。"""
    calls: list[dict] = []

    def fake_post(*_args, **kwargs):
        calls.append(kwargs)
        return FakeResponse(503, text="unavailable")

    monkeypatch.setattr("pixiv_novel_sync.ai.providers.requests.sessions.Session.post", fake_post)
    monkeypatch.setattr("pixiv_novel_sync.ai.providers._sleep_before_retry", lambda *_: None)

    config = dataclasses.replace(make_config("anthropic", max_retries=0), stream_enabled=False)
    provider = AnthropicProvider(config)
    with pytest.raises(AIProviderError):
        list(provider.stream_generate(
            [{"role": "user", "content": "hello"}],
            model="model-a",
            temperature=0.7,
            top_p=0.9,
            max_tokens=100,
        ))

    assert len(calls) == 1


def test_retry_backoff_is_clamped_to_60_seconds(monkeypatch):
    sleeps: list[float] = []

    def record_sleep(seconds, _is_cancelled=None, deadline=None):
        assert deadline is None
        sleeps.append(seconds)

    monkeypatch.setattr("pixiv_novel_sync.ai.providers._sleep_before_retry", record_sleep)

    def fake_post(*_args, **kwargs):
        return FakeResponse(503, text="unavailable")

    monkeypatch.setattr("pixiv_novel_sync.ai.providers.requests.sessions.Session.post", fake_post)

    provider = OpenAICompatibleProvider(make_config("openai_compatible", max_retries=7))
    with pytest.raises(AIProviderError):
        list(provider.stream_generate(
            [{"role": "user", "content": "hello"}],
            model="model-a",
            temperature=0.7,
            top_p=0.9,
            max_tokens=100,
        ))

    assert sleeps == [1, 2, 4, 8, 16, 32, 60]


def test_sleep_before_retry_checks_cancellation_between_slices(monkeypatch):
    from pixiv_novel_sync.ai.providers import _sleep_before_retry

    slept: list[float] = []

    def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr("pixiv_novel_sync.ai.providers.time.sleep", fake_sleep)

    checks = {"count": 0}

    def is_cancelled() -> bool:
        checks["count"] += 1
        # 首次（进入前）不取消，第一片 sleep 之后取消
        return checks["count"] >= 2

    with pytest.raises(AIProviderError) as excinfo:
        _sleep_before_retry(30.0, is_cancelled)

    assert excinfo.value.category == "cancelled"
    # 只经历了一个分片（<= 0.5s），未整段休眠 30 秒
    assert len(slept) == 1
    assert slept[0] <= 0.5


@pytest.mark.parametrize("provider_type", ["openai_compatible", "anthropic"])
@pytest.mark.parametrize("stream", [False, True])
def test_usage_ordinals_follow_every_retry_and_empty_stream_fallback_send(monkeypatch, provider_type, stream):
    calls, responses, allocations = [], [], []
    latest = {}

    def fake_post(*_args, **kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            response = FakeResponse(503, text="unavailable")
        elif kwargs["json"].get("stream"):
            lines = [
                'data: {"choices":[],"usage":{"prompt_tokens":10,"completion_tokens":0}}',
                'data: [DONE]',
            ] if provider_type == "openai_compatible" else [
                'data: {"type":"message_start","message":{"usage":{"input_tokens":10,"output_tokens":0}}}',
                'data: {"type":"message_delta","usage":{"output_tokens":0}}',
                'data: {"type":"message_stop"}',
            ]
            response = FakeResponse(200, lines=lines)
        else:
            payload = {
                "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2},
            } if provider_type == "openai_compatible" else {
                "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                "usage": {"input_tokens": 10, "output_tokens": 2},
            }
            response = FakeResponse(200, payload)
        responses.append(response)
        return response

    def guard():
        if allocations:
            previous = latest[allocations[-1]]
            assert previous["missing_reason"] != "pending"
        allocations.append(len(allocations) + 1)
        return allocations[-1]

    monkeypatch.setattr("pixiv_novel_sync.ai.providers.requests.sessions.Session.post", fake_post)
    monkeypatch.setattr("pixiv_novel_sync.ai.providers._sleep_before_retry", lambda *_: None)
    config = dataclasses.replace(make_config(provider_type, max_retries=1), stream_enabled=stream)
    provider = AnthropicProvider(config) if provider_type == "anthropic" else OpenAICompatibleProvider(config)
    try:
        chunks = list(provider.stream_generate(
            [{"role": "user", "content": "synthetic request"}],
            model="model-a", temperature=0.7, top_p=0.9, max_tokens=100,
            request_guard=guard,
            on_usage=lambda ordinal, usage: latest.__setitem__(ordinal, dict(usage)),
        ))
    finally:
        provider.close()

    expected_count = 3 if stream else 2
    assert allocations == list(range(1, expected_count + 1))
    assert len(calls) == len(latest) == expected_count
    assert latest[1]["input_tokens"] is None
    assert latest[1]["missing_reason"] == "interrupted"
    assert latest[expected_count]["complete"] is True
    assert latest[expected_count]["output_tokens"] == 2
    if stream:
        assert latest[2]["complete"] is True
        assert latest[2]["output_tokens"] == 0
    assert chunks[-1].type == "done"
    assert all(response.closed for response in responses)
    assert all(call["allow_redirects"] is False for call in calls)

# A2：网关把 delta.content / delta.text 返回成数组分段（[{"type":"text",...}]）时，
# 旧代码把数组当正文 yield 出去，下游 "".join(...) 抛 TypeError。非流式分支早有
# isinstance(str) 检查，流式两处补上同样的检查：非字符串的分段不当正文。
def test_openai_stream_ignores_non_string_delta_content(monkeypatch):
    def fake_post(*_args, **_kwargs):
        return FakeResponse(
            200,
            lines=[
                'data: {"choices":[{"delta":{"content":[{"type":"text","text":"x"}]}}]}',
                'data: {"choices":[{"delta":{"content":{"text":"y"}}}]}',
                'data: {"choices":[{"delta":{"content":"正文"},"finish_reason":"stop"}]}',
                "data: [DONE]",
            ],
        )

    monkeypatch.setattr("pixiv_novel_sync.ai.providers.requests.sessions.Session.post", fake_post)

    provider = OpenAICompatibleProvider(make_config("openai_compatible"))
    chunks = list(provider.stream_generate(
        [{"role": "user", "content": "hello"}],
        model="model-a",
        temperature=0.7,
        top_p=0.9,
        max_tokens=100,
    ))

    deltas = [chunk.text for chunk in chunks if chunk.type == "delta"]
    assert deltas == ["正文"]
    assert all(isinstance(chunk.text, str) for chunk in chunks)
    assert chunks[-1].type == "done"


def test_anthropic_stream_ignores_non_string_delta_text(monkeypatch):
    def fake_post(*_args, **_kwargs):
        return FakeResponse(
            200,
            lines=[
                'data: {"type":"message_start","message":{}}',
                'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":["x"]}}',
                'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"正文"}}',
                'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}',
                'data: {"type":"message_stop"}',
            ],
        )

    monkeypatch.setattr("pixiv_novel_sync.ai.providers.requests.sessions.Session.post", fake_post)

    provider = AnthropicProvider(make_config("anthropic"))
    chunks = list(provider.stream_generate(
        [{"role": "user", "content": "hello"}],
        model="model-a",
        temperature=0.7,
        top_p=0.9,
        max_tokens=100,
    ))

    deltas = [chunk.text for chunk in chunks if chunk.type == "delta"]
    assert deltas == ["正文"]
    assert all(isinstance(chunk.text, str) for chunk in chunks)
    assert chunks[-1].type == "done"


@pytest.mark.parametrize("provider_type", ["openai_compatible", "anthropic"])
def test_empty_stream_fallback_does_not_multiply_retries(monkeypatch, provider_type):
    """空流回退到非流式时最多探测 1 次，不再叠加 max_retries 把超时放大成多倍。"""
    calls: list[dict] = []

    def fake_post(*_args, **kwargs):
        calls.append(kwargs)
        if kwargs["json"].get("stream"):
            lines = (
                ['data: {"choices":[{"delta":{}}]}', "data: [DONE]"]
                if provider_type == "openai_compatible"
                else ['data: {"type":"message_start","message":{}}', 'data: {"type":"message_stop"}']
            )
            return FakeResponse(200, lines=lines)
        raise requests.ReadTimeout("fallback timed out")

    monkeypatch.setattr("pixiv_novel_sync.ai.providers.requests.sessions.Session.post", fake_post)
    monkeypatch.setattr("pixiv_novel_sync.ai.providers._sleep_before_retry", lambda *_: None)

    config = make_config(provider_type, max_retries=2)
    provider = AnthropicProvider(config) if provider_type == "anthropic" else OpenAICompatibleProvider(config)
    try:
        with pytest.raises(AIProviderError) as excinfo:
            list(provider.stream_generate(
                [{"role": "user", "content": "hello"}],
                model="model-a",
                temperature=0.7,
                top_p=0.9,
                max_tokens=100,
            ))
    finally:
        provider.close()

    assert excinfo.value.category == "network"
    # 1 次流式 + 1 次非流式回退（共 2 次），不会因 max_retries=2 变成 1 + 3 = 4 次
    assert len(calls) == 2
    assert [call["json"]["stream"] for call in calls] == [True, False]


class _TimedChunksResponse(FakeResponse):
    """按预定义块序列流式返回，支持在每次 yield 前推进虚拟单调时钟。"""

    def __init__(self, steps, *, status_code: int = 200) -> None:
        super().__init__(status_code)
        self._steps = list(steps)
        self.reads = 0

    def iter_content(self, chunk_size=None):
        del chunk_size
        for step in self._steps:
            self.reads += 1
            chunk = step() if callable(step) else step
            yield chunk


def test_openai_stream_ping_only_times_out_without_retry_or_fallback(monkeypatch):
    """SSE 仅持续吐 `: PING` 心跳而不输出正文/思考时，须在 timeout_seconds 处超时中断。"""
    from types import SimpleNamespace
    from pixiv_novel_sync.ai import providers as providers_mod

    now = {"t": 1000.0}

    def advance(seconds: float, data: bytes):
        def _chunk() -> bytes:
            now["t"] += seconds
            return data
        return _chunk

    monkeypatch.setattr(
        providers_mod,
        "time",
        SimpleNamespace(monotonic=lambda: now["t"], sleep=lambda s: now.__setitem__("t", now["t"] + s)),
    )
    calls: list[dict] = []
    response = _TimedChunksResponse([advance(5.0, b": PING\n\n") for _ in range(20)])

    def fake_post(*_args, **kwargs):
        calls.append(kwargs)
        return response

    monkeypatch.setattr("pixiv_novel_sync.ai.providers.requests.sessions.Session.post", fake_post)

    config = dataclasses.replace(make_config("openai_compatible", max_retries=2), timeout_seconds=30)
    provider = OpenAICompatibleProvider(config)
    try:
        with pytest.raises(AIProviderError) as excinfo:
            list(provider.stream_generate(
                [{"role": "user", "content": "hello"}],
                model="model-a",
                temperature=0.7,
                top_p=0.9,
                max_tokens=100,
            ))
    finally:
        provider.close()

    assert excinfo.value.category == "timeout"
    assert excinfo.value.scope == "model"
    assert len(calls) == 1
    assert response.reads == 6  # 6 × 5s = 30s 即立刻终止，不会读完 20 个心跳
    assert response.closed is True


def test_openai_stream_slow_headers_then_empty_done_skips_fallback(monkeypatch):
    """首包等待已经达到 timeout_seconds 后又收到空 `[DONE]`，应直接超时而非再发非流式回退。"""
    from types import SimpleNamespace
    from pixiv_novel_sync.ai import providers as providers_mod

    now = {"t": 1500.0}
    monkeypatch.setattr(
        providers_mod,
        "time",
        SimpleNamespace(monotonic=lambda: now["t"], sleep=lambda s: now.__setitem__("t", now["t"] + s)),
    )
    calls: list[dict] = []

    def fake_post(*_args, **kwargs):
        calls.append(kwargs)
        now["t"] += 30.0
        return FakeResponse(200, lines=["data: [DONE]"])

    monkeypatch.setattr("pixiv_novel_sync.ai.providers.requests.sessions.Session.post", fake_post)

    config = dataclasses.replace(make_config("openai_compatible", max_retries=2), timeout_seconds=30)
    provider = OpenAICompatibleProvider(config)
    try:
        with pytest.raises(AIProviderError) as excinfo:
            list(provider.stream_generate(
                [{"role": "user", "content": "hello"}],
                model="model-a",
                temperature=0.7,
                top_p=0.9,
                max_tokens=100,
            ))
    finally:
        provider.close()

    assert excinfo.value.category == "timeout"
    assert excinfo.value.scope == "model"
    assert len(calls) == 1


def test_openai_stream_reasoning_delta_keeps_stream_alive(monkeypatch):
    """深度思考模型持续产出 reasoning_content 时视为有实质进展，不应被静默超时误杀。"""
    from types import SimpleNamespace
    from pixiv_novel_sync.ai import providers as providers_mod

    now = {"t": 1000.0}

    def advance(seconds: float, data: bytes):
        def _chunk() -> bytes:
            now["t"] += seconds
            return data
        return _chunk

    monkeypatch.setattr(
        providers_mod,
        "time",
        SimpleNamespace(monotonic=lambda: now["t"], sleep=lambda s: now.__setitem__("t", now["t"] + s)),
    )
    response = _TimedChunksResponse([
        advance(20.0, b'data: {"choices":[{"delta":{"reasoning_content":"step 1"}}]}\n\n'),
        advance(20.0, b'data: {"choices":[{"delta":{"reasoning_content":"step 2"}}]}\n\n'),
        advance(20.0, b'data: {"choices":[{"delta":{"reasoning":"step 3"}}]}\n\n'),
        advance(10.0, b'data: {"choices":[{"delta":{"content":"final answer"},"finish_reason":"stop"}]}\n\n'),
        b"data: [DONE]\n\n",
    ])
    monkeypatch.setattr("pixiv_novel_sync.ai.providers.requests.sessions.Session.post", lambda *_a, **_kw: response)

    config = dataclasses.replace(make_config("openai_compatible", max_retries=0), timeout_seconds=30)
    provider = OpenAICompatibleProvider(config)
    try:
        chunks = list(provider.stream_generate(
            [{"role": "user", "content": "hello"}],
            model="model-a",
            temperature=0.7,
            top_p=0.9,
            max_tokens=100,
        ))
    finally:
        provider.close()

    # 总耗时 70s > timeout_seconds(30s)，但每次间隔 <= 20s 且有思考增量，正常成功
    assert now["t"] == pytest.approx(1070.0)
    assert [c.text for c in chunks if c.type == "delta"] == ["final answer"]
    assert chunks[-1].type == "done"


def test_anthropic_stream_ping_times_out_and_thinking_keeps_alive(monkeypatch):
    """Anthropic 连续 ping 超时断开；Extended Thinking 持续思考则保持存活。"""
    from types import SimpleNamespace
    from pixiv_novel_sync.ai import providers as providers_mod

    now = {"t": 2000.0}

    def advance(seconds: float, data: bytes):
        def _chunk() -> bytes:
            now["t"] += seconds
            return data
        return _chunk

    monkeypatch.setattr(
        providers_mod,
        "time",
        SimpleNamespace(monotonic=lambda: now["t"], sleep=lambda s: now.__setitem__("t", now["t"] + s)),
    )

    ping_calls: list[dict] = []
    ping_resp = _TimedChunksResponse([
        b'data: {"type":"message_start","message":{}}\n\n',
        *[advance(10.0, b'data: {"type":"ping"}\n\n') for _ in range(10)],
    ])

    def fake_post_ping(*_args, **kwargs):
        ping_calls.append(kwargs)
        return ping_resp

    monkeypatch.setattr("pixiv_novel_sync.ai.providers.requests.sessions.Session.post", fake_post_ping)
    config = dataclasses.replace(make_config("anthropic", max_retries=2), timeout_seconds=30)
    provider = AnthropicProvider(config)
    try:
        with pytest.raises(AIProviderError) as excinfo:
            list(provider.stream_generate(
                [{"role": "user", "content": "hello"}],
                model="model-a",
                temperature=0.7,
                top_p=0.9,
                max_tokens=100,
            ))
        assert excinfo.value.category == "timeout"
        assert excinfo.value.scope == "model"
        assert len(ping_calls) == 1
        assert ping_resp.reads == 4  # message_start + 3 × 10s ping

        now["t"] = 3000.0
        thinking_resp = _TimedChunksResponse([
            b'data: {"type":"message_start","message":{}}\n\n',
            advance(20.0, b'data: {"type":"content_block_delta","delta":{"type":"thinking_delta","thinking":"t1"}}\n\n'),
            advance(20.0, b'data: {"type":"content_block_delta","delta":{"type":"thinking_delta","thinking":"t2"}}\n\n'),
            advance(10.0, b'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"OK"}}\n\n'),
            b'data: {"type":"message_delta","delta":{"stop_reason":"end_turn"}}\n\n',
            b'data: {"type":"message_stop"}\n\n',
        ])
        monkeypatch.setattr("pixiv_novel_sync.ai.providers.requests.sessions.Session.post", lambda *_a, **_kw: thinking_resp)
        chunks = list(provider.stream_generate(
            [{"role": "user", "content": "hello"}],
            model="model-a",
            temperature=0.7,
            top_p=0.9,
            max_tokens=100,
        ))
    finally:
        provider.close()

    assert [c.text for c in chunks if c.type == "delta"] == ["OK"]
    assert chunks[-1].type == "done"


def test_non_stream_slow_drip_body_times_out(monkeypatch):
    """非流式响应体持续慢速滴水超过 timeout_seconds 时触发超时并关闭连接。"""
    from types import SimpleNamespace
    from pixiv_novel_sync.ai import providers as providers_mod

    now = {"t": 4000.0}

    def advance(seconds: float, data: bytes):
        def _chunk() -> bytes:
            now["t"] += seconds
            return data
        return _chunk

    monkeypatch.setattr(
        providers_mod,
        "time",
        SimpleNamespace(monotonic=lambda: now["t"], sleep=lambda s: now.__setitem__("t", now["t"] + s)),
    )
    resp = _TimedChunksResponse([
        advance(15.0, b" "),
        advance(15.0, b" "),
        advance(15.0, b'{"choices":[{"message":{"content":"late"}}]}'),
    ])
    monkeypatch.setattr("pixiv_novel_sync.ai.providers.requests.sessions.Session.post", lambda *_a, **_kw: resp)

    config = dataclasses.replace(make_config("openai_compatible", max_retries=0), timeout_seconds=30, stream_enabled=False)
    provider = OpenAICompatibleProvider(config)
    try:
        with pytest.raises(AIProviderError) as excinfo:
            list(provider.stream_generate(
                [{"role": "user", "content": "hello"}],
                model="model-a",
                temperature=0.7,
                top_p=0.9,
                max_tokens=100,
            ))
    finally:
        provider.close()

    assert excinfo.value.category == "timeout"
    assert excinfo.value.scope == "model"
    assert resp.reads == 2
    assert resp.closed is True

