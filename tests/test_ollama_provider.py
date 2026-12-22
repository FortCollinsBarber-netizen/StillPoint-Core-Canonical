from __future__ import annotations

import json
import os
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from stillpoint import cli, supervisor_service
from stillpoint.db import CompanyDB
from stillpoint.providers import OllamaProvider, make_provider
from stillpoint.providers.base import IncompleteResponseError
from stillpoint.registry import AgentRegistry
from stillpoint.runtime import CompanyRuntime
from stillpoint.supervisor import SupervisorConfig, execute_targeted_research

ROOT = Path(__file__).resolve().parents[1]


class _LocalOllamaServer:
    """In-process HTTP mock for Ollama on 127.0.0.1:0 (zero external calls)."""

    def __init__(self, responder):
        self.responder = responder
        self.requests: list[tuple[str, dict]] = []
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length).decode("utf-8") if length else "{}"
                payload = json.loads(body)
                server_ref.requests.append((self.path, payload))
                status, response_payload = server_ref.responder(self.path, payload)
                raw = json.dumps(response_payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, format, *args):
                return

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.host, self.port = self.httpd.server_address
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def chat_url(self) -> str:
        return f"http://{self.host}:{self.port}/api/chat"

    @property
    def embeddings_url(self) -> str:
        return f"http://{self.host}:{self.port}/api/embeddings"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


class OllamaProviderTests(unittest.TestCase):
    def test_chat_request_and_response_parsing(self):
        def respond(path, payload):
            self.assertEqual(path, "/api/chat")
            self.assertIs(payload["stream"], False)
            return 200, {
                "model": payload["model"],
                "message": {"role": "assistant", "content": "Local Qwen response."},
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 14,
                "eval_count": 6,
            }

        with _LocalOllamaServer(respond) as srv:
            provider = OllamaProvider(
                endpoint=srv.chat_url,
                default_model="qwen3:8b",
                sleep=lambda _: None,
            )
            result = provider.generate(
                system="ROLE: builder",
                prompt="Write a short local check.",
                model="default",
                max_output_tokens=128,
            )

        self.assertEqual(result.text, "Local Qwen response.")
        self.assertEqual(result.model, "qwen3:8b")
        self.assertEqual(result.status, "completed")
        self.assertFalse(result.truncated)
        self.assertEqual(
            result.usage,
            {"input_tokens": 14, "output_tokens": 6, "total_tokens": 20},
        )
        self.assertEqual(len(srv.requests), 1)
        sent_path, sent_payload = srv.requests[0]
        self.assertEqual(sent_path, "/api/chat")
        self.assertEqual(sent_payload["model"], "qwen3:8b")
        self.assertIs(sent_payload["stream"], False)
        self.assertEqual(sent_payload["options"], {"num_predict": 128})
        self.assertEqual(sent_payload["messages"][0], {"role": "system", "content": "ROLE: builder"})
        self.assertEqual(sent_payload["messages"][1], {"role": "user", "content": "Write a short local check."})

    def test_json_schema_forwarded_as_format(self):
        schema = {"type": "object", "properties": {"ok": {"type": "boolean"}}, "required": ["ok"]}

        def respond(path, payload):
            return 200, {
                "model": payload["model"],
                "message": {"role": "assistant", "content": json.dumps({"ok": True})},
                "done": True,
            }

        with _LocalOllamaServer(respond) as srv:
            provider = OllamaProvider(endpoint=srv.chat_url, sleep=lambda _: None)
            result = provider.generate(
                system="Return JSON",
                prompt="Check",
                model="qwen3:8b",
                json_schema=schema,
            )

        self.assertEqual(json.loads(result.text), {"ok": True})
        self.assertEqual(srv.requests[0][1]["format"], schema)

    def test_custom_env_vars_and_no_api_key_required(self):
        def respond(path, payload):
            return 200, {
                "model": payload["model"],
                "message": {"role": "assistant", "content": "Env routed."},
                "done": True,
            }

        with _LocalOllamaServer(respond) as srv:
            env = {
                "STILLPOINT_PROVIDER": "ollama",
                "STILLPOINT_MODEL": "qwen3:14b-local",
                "STILLPOINT_OLLAMA_URL": srv.chat_url,
            }
            with patch.dict(os.environ, env, clear=False):
                os.environ.pop("XAI_API_KEY", None)
                provider = make_provider("ollama")
                self.assertIsInstance(provider, OllamaProvider)
                self.assertEqual(provider.endpoint, srv.chat_url)
                self.assertEqual(provider.default_model, "qwen3:14b-local")
                res = provider.generate(system="S", prompt="P", model="")
                self.assertEqual(res.text, "Env routed.")
                self.assertEqual(res.model, "qwen3:14b-local")

                sup_cfg = supervisor_service._config(start_offices=False)
                self.assertEqual(sup_cfg.provider_name, "ollama")
                self.assertEqual(sup_cfg.default_model, "qwen3:14b-local")
                self.assertIsNone(sup_cfg.provider_api_key)

                with tempfile.TemporaryDirectory() as d:
                    rt = cli._runtime(Path(d), "ollama")
                    try:
                        self.assertEqual(rt.default_model, "qwen3:14b-local")
                        self.assertIsInstance(getattr(rt.provider, "_provider", rt.provider), OllamaProvider)
                    finally:
                        rt.db.close()

    def test_supervisor_default_model_for_ollama(self):
        env = {"STILLPOINT_PROVIDER": "ollama", "STILLPOINT_MODEL": ""}
        with patch.dict(os.environ, env, clear=False):
            cfg = supervisor_service._config(start_offices=False)
            self.assertEqual(cfg.provider_name, "ollama")
            self.assertEqual(cfg.default_model, "qwen3:8b")

    def test_incomplete_response_raises(self):
        def respond(path, payload):
            return 200, {
                "model": "qwen3:8b",
                "message": {"role": "assistant", "content": "partial text"},
                "done": False,
            }

        with _LocalOllamaServer(respond) as srv:
            provider = OllamaProvider(endpoint=srv.chat_url, sleep=lambda _: None)
            with self.assertRaises(IncompleteResponseError) as ctx:
                provider.generate(system="S", prompt="P", model="qwen3:8b")
            self.assertEqual(ctx.exception.partial_text, "partial text")

    def test_http_error_and_retry_handling(self):
        attempts = {"count": 0}

        def respond_retry(path, payload):
            attempts["count"] += 1
            if attempts["count"] < 2:
                return 503, {"error": "temporarily busy"}
            return 200, {
                "model": "qwen3:8b",
                "message": {"role": "assistant", "content": "Recovered after 503."},
                "done": True,
            }

        with _LocalOllamaServer(respond_retry) as srv:
            provider = OllamaProvider(endpoint=srv.chat_url, sleep=lambda _: None, max_retries=3)
            res = provider.generate(system="S", prompt="P", model="qwen3:8b")
            self.assertEqual(res.text, "Recovered after 503.")
            self.assertEqual(attempts["count"], 2)

        def respond_404(path, payload):
            return 404, {"error": "model not found"}

        with _LocalOllamaServer(respond_404) as srv:
            provider = OllamaProvider(endpoint=srv.chat_url, sleep=lambda _: None, max_retries=3)
            with self.assertRaisesRegex(RuntimeError, "Ollama HTTP 404"):
                provider.generate(system="S", prompt="P", model="missing:model")
            self.assertEqual(len(srv.requests), 1)

    def test_timeout_handling(self):
        def respond_slow(path, payload):
            time.sleep(0.35)
            return 200, {"model": "qwen3:8b", "message": {"role": "assistant", "content": "late"}, "done": True}

        with _LocalOllamaServer(respond_slow) as srv:
            provider = OllamaProvider(
                endpoint=srv.chat_url,
                timeout_seconds=0.05,
                sleep=lambda _: None,
                max_retries=1,
            )
            with self.assertRaisesRegex(RuntimeError, "Ollama request failed"):
                provider.generate(system="S", prompt="P", model="qwen3:8b")

    def test_local_embeddings_endpoint(self):
        def respond(path, payload):
            self.assertEqual(path, "/api/embeddings")
            self.assertEqual(payload["model"], "nomic-embed-text:latest")
            self.assertEqual(payload["prompt"], "hello stillpoint")
            return 200, {"embedding": [0.1, -0.25, 0.75]}

        with _LocalOllamaServer(respond) as srv:
            provider = OllamaProvider(endpoint=srv.chat_url, sleep=lambda _: None)
            self.assertEqual(provider.embeddings_endpoint, srv.embeddings_url)
            vec = provider.embed("hello stillpoint")
            self.assertEqual(vec, [0.1, -0.25, 0.75])

    def test_company_runtime_and_targeted_research_with_ollama(self):
        def respond(path, payload):
            user_prompt = payload["messages"][-1]["content"]
            if "Begin with exactly one judgment word" in user_prompt:
                content = "PASS\nReviewed locally by Ollama."
            else:
                content = "Completed local research output via Ollama."
            return 200, {
                "model": payload["model"],
                "message": {"role": "assistant", "content": content},
                "done": True,
                "prompt_eval_count": 20,
                "eval_count": 10,
            }

        with _LocalOllamaServer(respond) as srv, tempfile.TemporaryDirectory() as d:
            root = Path(d)
            with patch.dict(
                os.environ,
                {"STILLPOINT_OLLAMA_URL": srv.chat_url, "STILLPOINT_MODEL": "qwen3:8b", "STILLPOINT_SMART_ROUTING": "0"},
                clear=False,
            ):
                rt = CompanyRuntime(
                    root=root,
                    db=CompanyDB(root / "state" / "company.sqlite"),
                    registry=AgentRegistry(ROOT / "config" / "agents.json"),
                    provider=make_provider("ollama"),
                    default_model="qwen3:8b",
                    smart_routing=False,
                )
                try:
                    outcome = rt.submit("Summarize local architecture notes.")
                    self.assertEqual(outcome.status.value, "completed")
                    self.assertIn("Completed local research output via Ollama.", outcome.final_output)

                    evidence = root / "evidence.txt"
                    evidence.write_text("Local Ollama research source.", encoding="utf-8")
                    import hashlib
                    task_id = rt.enqueue(
                        "Prepare an evidence packet with citations from the attached local evidence.",
                        evidence=[(str(evidence), hashlib.sha256(evidence.read_bytes()).hexdigest())],
                    )
                    rt.orchestra_triage(task_id)
                finally:
                    rt.db.close()

                cfg = SupervisorConfig(
                    root=root,
                    provider_name="ollama",
                    default_model="qwen3:8b",
                    start_office_workers=False,
                )
                targeted = execute_targeted_research(cfg, task_id)
                self.assertEqual(targeted["status"], "completed")


if __name__ == "__main__":
    unittest.main()
