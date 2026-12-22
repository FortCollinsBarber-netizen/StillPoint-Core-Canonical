from __future__ import annotations

import json
import os
import time
import urllib.error
import urllib.request
from typing import Any, Callable
from urllib.request import Request

from .base import GenerateRequest, IncompleteResponseError, ProviderResult

DEFAULT_OLLAMA_CHAT_URL = "http://127.0.0.1:11434/api/chat"
DEFAULT_OLLAMA_EMBEDDINGS_URL = "http://127.0.0.1:11434/api/embeddings"
DEFAULT_OLLAMA_MODEL = "qwen3:8b"
DEFAULT_OLLAMA_EMBED_MODEL = "nomic-embed-text:latest"
RETRYABLE_HTTP = {408, 429, 500, 502, 503, 504}
MAX_RETRIES = 3
MAX_SLEEP = 10.0


def _derive_embeddings_url(chat_url: str) -> str:
    stripped = chat_url.rstrip("/")
    if stripped.endswith("/api/chat"):
        return stripped[: -len("/api/chat")] + "/api/embeddings"
    if stripped.endswith("/api/generate"):
        return stripped[: -len("/api/generate")] + "/api/embeddings"
    return DEFAULT_OLLAMA_EMBEDDINGS_URL


class OllamaProvider:
    """Local Ollama provider using /api/chat and /api/embeddings with zero external API keys."""

    def __init__(
        self,
        timeout_seconds: int = 300,
        *,
        endpoint: str | None = None,
        embeddings_endpoint: str | None = None,
        default_model: str | None = None,
        default_embed_model: str | None = None,
        urlopen: Callable | None = None,
        sleep: Callable[[float], None] | None = None,
        max_retries: int = MAX_RETRIES,
    ):
        self.endpoint = (
            endpoint or os.getenv("STILLPOINT_OLLAMA_URL") or DEFAULT_OLLAMA_CHAT_URL
        ).strip()
        self.embeddings_endpoint = (
            embeddings_endpoint
            or os.getenv("STILLPOINT_OLLAMA_EMBEDDINGS_URL")
            or _derive_embeddings_url(self.endpoint)
        ).strip()
        self.default_model = (
            default_model or os.getenv("STILLPOINT_MODEL") or DEFAULT_OLLAMA_MODEL
        ).strip()
        self.default_embed_model = (
            default_embed_model
            or os.getenv("STILLPOINT_OLLAMA_EMBED_MODEL")
            or DEFAULT_OLLAMA_EMBED_MODEL
        ).strip()
        self.timeout_seconds = timeout_seconds
        self.max_retries = max(1, int(max_retries))
        self._urlopen = urlopen or urllib.request.urlopen
        self._sleep = sleep or time.sleep

    def generate(
        self,
        *,
        system: str,
        prompt: str,
        model: str,
        tools=None,
        **kwargs,
    ) -> ProviderResult:
        effective_model = (model or "").strip()
        if not effective_model or effective_model == "default":
            effective_model = self.default_model
        request = GenerateRequest(
            system=system,
            prompt=prompt,
            model=effective_model,
            tools=[],
            effort=str(kwargs.get("effort") or "medium"),
            max_output_tokens=kwargs.get("max_output_tokens"),
            cache_key=kwargs.get("cache_key") or kwargs.get("prompt_cache_key"),
            json_schema=kwargs.get("json_schema"),
            json_schema_name=str(kwargs.get("json_schema_name") or "result"),
            task_id=kwargs.get("task_id"),
            phase=kwargs.get("phase"),
        )
        return self.generate_request(request)

    def generate_request(self, request: GenerateRequest) -> ProviderResult:
        effective_model = (request.model or "").strip()
        if not effective_model or effective_model == "default":
            effective_model = self.default_model
        payload = self._chat_payload(request, effective_model)
        data = self._post_json(self.endpoint, payload)
        return self._chat_result(data, fallback_model=effective_model)

    def embed(self, text: str, *, model: str | None = None) -> list[float]:
        embed_model = (model or self.default_embed_model).strip() or DEFAULT_OLLAMA_EMBED_MODEL
        payload = {"model": embed_model, "prompt": text}
        data = self._post_json(self.embeddings_endpoint, payload)
        vector = data.get("embedding")
        if vector is None and isinstance(data.get("embeddings"), list) and data["embeddings"]:
            vector = data["embeddings"][0]
        if not isinstance(vector, list) or not all(isinstance(v, (int, float)) for v in vector):
            raise RuntimeError("Ollama embeddings response did not contain a numeric embedding vector")
        return [float(v) for v in vector]

    def _chat_payload(self, request: GenerateRequest, model: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model,
            "messages": [
                {"role": "system", "content": request.system},
                {"role": "user", "content": request.prompt},
            ],
            "stream": False,
        }
        if request.json_schema:
            payload["format"] = request.json_schema
        if request.max_output_tokens is not None:
            payload["options"] = {"num_predict": int(request.max_output_tokens)}
        return payload

    def _post_json(self, url: str, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(payload).encode("utf-8")
        last_error: Exception | None = None
        for attempt in range(self.max_retries):
            http = Request(
                url,
                data=body,
                headers={
                    "Content-Type": "application/json",
                    "User-Agent": "stillpoint/5.1",
                },
                method="POST",
            )
            try:
                with self._urlopen(http, timeout=self.timeout_seconds) as response:
                    raw = response.read().decode("utf-8")
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    raise RuntimeError("Ollama response JSON must be an object")
                return parsed
            except urllib.error.HTTPError as exc:
                err_body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
                last_error = RuntimeError(f"Ollama HTTP {exc.code}: {err_body[:1000]}")
                if exc.code not in RETRYABLE_HTTP:
                    break
                if attempt < self.max_retries - 1:
                    self._sleep(min(MAX_SLEEP, float(2 ** attempt)))
            except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
                last_error = exc
                if attempt < self.max_retries - 1:
                    self._sleep(min(MAX_SLEEP, float(2 ** attempt)))
        if isinstance(last_error, RuntimeError):
            raise last_error
        raise RuntimeError(f"Ollama request failed after retries: {last_error}")

    def _chat_result(self, data: dict[str, Any], *, fallback_model: str) -> ProviderResult:
        if "error" in data and data["error"]:
            raise RuntimeError(f"Ollama error: {data['error']}")
        text = ""
        message = data.get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            text = message["content"]
        elif isinstance(data.get("response"), str):
            text = data["response"]

        done = data.get("done", True)
        done_reason = str(data.get("done_reason") or "").strip().lower()
        if done is False:
            raise IncompleteResponseError(
                "Ollama response incomplete (done=false)",
                partial_text=text,
            )
        if not text:
            raise RuntimeError("Ollama response contained no readable text output")

        usage: dict[str, Any] | None = None
        prompt_tokens = data.get("prompt_eval_count")
        output_tokens = data.get("eval_count")
        if isinstance(prompt_tokens, int) or isinstance(output_tokens, int):
            p = int(prompt_tokens or 0)
            o = int(output_tokens or 0)
            usage = {
                "input_tokens": p,
                "output_tokens": o,
                "total_tokens": p + o,
            }

        return ProviderResult(
            text=text,
            model=str(data.get("model") or fallback_model),
            raw=data,
            usage=usage,
            status="completed",
            truncated=(done_reason == "length"),
        )
