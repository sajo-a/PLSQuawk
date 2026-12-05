"""Your own AI provider: the endpoint, model and key you set.

One request, one answer, over HTTPS with Python's own client (no vendor SDK, so nothing is tied to one
company). Two request formats:

* "openai":    POST <endpoint>/chat/completions, the OpenAI chat format. Also used by Azure OpenAI,
               OpenRouter, local servers (LM Studio, Ollama) and many company gateways.
* "anthropic": POST <endpoint>/v1/messages, the Anthropic Messages format.

This is the only module that opens a connection to another computer, and only when the user has
approved the exact request on the preview page. The key goes in a request header and nowhere else:
it is never put in the request body, a log, an error message or a file.
"""

from __future__ import annotations

import http.client
import json
import socket
import time
import ssl
import threading
import urllib.error
import urllib.request
from urllib.parse import urlsplit

from .credentials import STYLES, AiSettings
from .provider import TIME_LIMIT_RANGE, ProviderError, ProviderRequest, ProviderResponse

ANTHROPIC_VERSION = "2026-10-21"
LOOPBACK = {"127.0.0.1", "localhost", "::1"}


class SettingsError(ValueError):
    """The settings cannot be used; the message is shown to the user."""


def request_url(s: AiSettings) -> str:
    """The full URL for the chosen format, from what the user typed (a base URL or the full address)."""
    base = s.endpoint.strip().rstrip("/")
    if s.style == "anthropic":
        return base if base.endswith("/messages") else (base + "/messages" if base.endswith("/v1")
                                                        else base + "/v1/messages")
    return base if base.endswith("/chat/completions") else base + "/chat/completions"


def check_settings(s: AiSettings) -> str:
    """The request URL, or SettingsError. HTTPS only, except a local test endpoint the user allowed."""
    if s.style not in STYLES:
        raise SettingsError("choose a request format")
    if not s.model.strip():
        raise SettingsError("enter the model name")
    low, high = TIME_LIMIT_RANGE
    if not isinstance(s.time_limit_s, int) or not low <= s.time_limit_s <= high:
        raise SettingsError(f"the time limit must be a whole number of seconds from {low} to {high}")
    url = request_url(s)
    parts = urlsplit(url)
    if parts.scheme == "https" and parts.hostname:
        return url
    if parts.scheme == "http" and parts.hostname in LOOPBACK:
        if s.allow_local_http:
            return url
        raise SettingsError("an http:// address is only allowed for a local test server, and only when you tick "
                            "'Allow a local test server'")
    raise SettingsError("the endpoint must start with https://")


def host_of(s: AiSettings) -> str:
    return urlsplit(request_url(s)).hostname or ""


def _staged_opener(report) -> urllib.request.OpenerDirector:
    """urllib's own opener (system proxies and certificate store), with connections that report when they have
    connected, when the request has been sent and when the answer starts to arrive."""

    class Staged:
        def connect(self):
            super().connect()
            report("connected")

        def getresponse(self):
            report("waiting")
            response = super().getresponse()
            report("processing")
            return response

    class StagedHTTPS(Staged, http.client.HTTPSConnection):
        pass

    class StagedHTTP(Staged, http.client.HTTPConnection):
        pass

    class HTTPS(urllib.request.HTTPSHandler):
        def https_open(self, req):
            return self.do_open(StagedHTTPS, req, context=ssl.create_default_context())

    class HTTP(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(StagedHTTP, req)

    return urllib.request.build_opener(HTTPS(), HTTP())


class HttpProvider:
    id = "byo"
    reports_progress = True             # says when it has connected and when the answer arrives
    sends_data = True

    def __init__(self, settings: AiSettings, key: str, opener=None):
        self.settings = settings
        self.url = check_settings(settings)
        if not key:
            raise SettingsError("no API key is set")
        self._key = key
        self.host = host_of(settings)
        self.connection = settings.name
        self.time_limit_s = settings.time_limit_s
        self.label = f"{settings.name}: {settings.model} at {self.host} (your key)"
        self._open = opener                 # tests may pass their own; otherwise one that reports stages

    def __repr__(self) -> str:                       # never show the key, even in a traceback
        return f"HttpProvider({self.settings.style}, {self.settings.model}, {host_of(self.settings)})"

    # -------------------------------------------------------------- request

    def _headers_and_body(self, r: ProviderRequest) -> tuple[dict, dict]:
        s = self.settings
        headers = {"Content-Type": "application/json", "Accept": "application/json",
                   "User-Agent": "plsql-translator"}
        if s.style == "anthropic":
            headers.update({"x-api-key": self._key, "anthropic-version": ANTHROPIC_VERSION})
            body = {"model": r.model, "max_tokens": r.max_output_tokens, "system": r.system_text,
                    "messages": [{"role": "user", "content": r.user_text}]}
            return headers, body
        host = host_of(s)
        if host.endswith(".azure.com"):
            headers["api-key"] = self._key                     # Azure OpenAI
        else:
            headers["Authorization"] = f"Bearer {self._key}"
        # OpenAI and Azure OpenAI take max_completion_tokens; most other chat-format servers take max_tokens.
        limit = "max_completion_tokens" if host == "api.openai.com" or host.endswith(".azure.com") else "max_tokens"
        body = {"model": r.model, limit: r.max_output_tokens,
                "messages": [{"role": "system", "content": r.system_text}, {"role": "user", "content": r.user_text}]}
        return headers, body

    def generate(self, request: ProviderRequest, cancel: threading.Event | None = None,
                 progress=None) -> ProviderResponse:
        if cancel is not None and cancel.is_set():
            raise ProviderError("cancelled_or_unknown", "cancelled before sending")
        headers, body = self._headers_and_body(request)
        req = urllib.request.Request(self.url, data=json.dumps(body).encode("utf-8"), headers=headers, method="POST")
        try:
            # The system certificate store is used, so company proxies with their own certificates work.
            # timeout= bounds each wait on the connection; the clock check bounds the whole answer, so a
            # server that trickles bytes cannot keep the request open past the time limit.
            started, limit = time.monotonic(), request.timeout_s
            report = progress or (lambda stage: None)
            report("sending")
            if self._open is not None:
                opened = self._open(req, timeout=limit, context=ssl.create_default_context())
            else:
                opened = _staged_opener(report).open(req, timeout=limit)
            with opened as resp:
                request_id = resp.headers.get("request-id") or resp.headers.get("x-request-id")
                chunks = []
                read = getattr(resp, "read1", resp.read)
                while True:
                    if time.monotonic() - started > limit:
                        raise ProviderError("timeout", "no complete answer within the time limit")
                    piece = read(65536)
                    if not piece:
                        break
                    chunks.append(piece)
                raw = b"".join(chunks)
        except urllib.error.HTTPError as exc:
            raise self._http_error(exc) from None
        except (TimeoutError, socket.timeout):
            raise ProviderError("timeout", "no answer within the time limit") from None
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, (TimeoutError, socket.timeout)):
                raise ProviderError("timeout", "no answer within the time limit") from None
            raise ProviderError("network", self._scrub(str(reason))) from None
        except OSError as exc:
            raise ProviderError("network", self._scrub(str(exc))) from None
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise ProviderError("malformed", "the answer was not JSON") from None
        return self._read(data, request_id)

    # -------------------------------------------------------------- answer

    def _read(self, data: dict, request_id: str | None) -> ProviderResponse:
        try:
            if self.settings.style == "anthropic":
                if data.get("stop_reason") == "refusal":
                    raise ProviderError("refused", "the model declined the request")
                text = "".join(b.get("text", "") for b in data["content"] if b.get("type") == "text")
                usage = data.get("usage") or {}
                finish = {"end_turn": "stop", "max_tokens": "length"}.get(data.get("stop_reason"), "stop")
                return ProviderResponse(text=text, input_tokens=usage.get("input_tokens"),
                                        output_tokens=usage.get("output_tokens"),
                                        request_id=request_id or data.get("id"), finish_reason=finish)
            choice = data["choices"][0]
            text = choice["message"].get("content") or ""
            if choice.get("finish_reason") == "content_filter":
                raise ProviderError("refused", "the provider's content filter stopped the answer")
            usage = data.get("usage") or {}
            return ProviderResponse(text=text, input_tokens=usage.get("prompt_tokens"),
                                    output_tokens=usage.get("completion_tokens"),
                                    request_id=request_id or data.get("id"),
                                    finish_reason=choice.get("finish_reason") or "stop")
        except (KeyError, IndexError, TypeError, AttributeError):
            raise ProviderError("malformed", "the answer did not have the expected shape") from None

    def _http_error(self, exc: urllib.error.HTTPError) -> ProviderError:
        status = exc.code
        try:
            payload = json.loads(exc.read().decode("utf-8", "replace"))
        except (ValueError, OSError):
            payload = {}
        err = payload.get("error") if isinstance(payload, dict) else None
        err = err if isinstance(err, dict) else {}
        kind_text = f"{err.get('type', '')} {err.get('code', '')}".lower()
        message = self._scrub(str(err.get("message", "")))[:300]
        detail = f"HTTP {status}" + (f": {message}" if message else "")
        if status in (401, 403):
            return ProviderError("auth", detail)
        if status == 402 or "insufficient_quota" in kind_text or "billing" in kind_text:
            return ProviderError("quota", detail)
        if status == 404:
            return ProviderError("model_unavailable", detail)
        if status == 413 or "context_length" in kind_text or "too long" in message.lower() \
                or "maximum context" in message.lower():
            return ProviderError("too_large", detail)
        if status == 429:
            return ProviderError("rate_limit", detail)
        if status in (408, 504):
            return ProviderError("timeout", detail)
        if status >= 500:
            return ProviderError("server", detail)
        return ProviderError("rejected", detail)

    def _scrub(self, text: str) -> str:
        """Error text from a server could echo the key back; never pass it on."""
        return text.replace(self._key, "[key]") if self._key else text
