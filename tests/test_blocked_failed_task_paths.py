from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from stillpoint.budgets import BudgetExceeded, BudgetLimits
from stillpoint.db import CompanyDB
from stillpoint.models import TaskStatus
from stillpoint.providers.base import IncompleteResponseError, ProviderResult
from stillpoint.registry import AgentRegistry
from stillpoint.runtime import CompanyRuntime

ROOT = Path(__file__).resolve().parents[1]


class _ScriptedProvider:
    def __init__(self, handler):
        self.handler = handler
        self.calls: list[dict] = []

    def generate(self, *, system: str, prompt: str, model: str, tools=None, **kwargs) -> ProviderResult:
        self.calls.append({"system": system, "prompt": prompt, "model": model, "kwargs": kwargs})
        return self.handler(len(self.calls), system, prompt, kwargs)


class BlockedAndFailedTaskPathTests(unittest.TestCase):
    def _make_runtime(self, root: Path, provider, *, smart: bool = False) -> CompanyRuntime:
        return CompanyRuntime(
            root=root,
            db=CompanyDB(root / "state" / "company.sqlite"),
            registry=AgentRegistry(ROOT / "config" / "agents.json"),
            provider=provider,
            default_model="qwen3:8b",
            smart_routing=smart,
        )

    def test_review_halt_blocks_task_and_repair_recovers_to_completed(self):
        mode = {"allow_pass": False}

        def handler(call_idx, system, prompt, kwargs):
            if kwargs.get("json_schema_name") == "authority_assessment":
                return ProviderResult(
                    text='{"action_family":"none","mode":"unknown","target":"unknown","confidence":0.5,"reason":"local"}',
                    model="qwen3:8b",
                )
            if kwargs.get("json_schema"):
                return ProviderResult(
                    text='{"primary":"builder","contributors":[],"capabilities":[],"research_required":false,"review_required":true,"review_reason":"verify safety","expected_artifact":"code","external_action_intent":"none","approval_required":false,"approval_reason":"","routing_reason":"Builder with mandatory review."}',
                    model="qwen3:8b",
                )
            if "Begin with exactly one judgment word" in prompt:
                if mode["allow_pass"]:
                    return ProviderResult(text="PASS\nRepaired deliverable passes review.", model="qwen3:8b")
                return ProviderResult(text="HALT\nMissing required verification checks.", model="qwen3:8b")
            return ProviderResult(text="Builder implementation v1.", model="qwen3:8b")

        with tempfile.TemporaryDirectory() as d:
            rt = self._make_runtime(Path(d), _ScriptedProvider(handler), smart=True)
            try:
                outcome = rt.submit("Implement local module with review.")
                self.assertEqual(outcome.status, TaskStatus.BLOCKED)
                task = rt.db.get_task(outcome.task_id)
                self.assertEqual(task["status"], "blocked")
                self.assertIn("HALT", task["review_output"])

                mode["allow_pass"] = True
                recovered = rt.repair(outcome.task_id, "Add the missing verification checks.")
                self.assertEqual(recovered.status, TaskStatus.COMPLETED)
                task_after = rt.db.get_task(outcome.task_id)
                self.assertEqual(task_after["status"], "completed")
                self.assertIn("PASS", task_after["review_output"])
            finally:
                rt.db.close()

    def test_failed_correction_review_blocks_task(self):
        def handler(call_idx, system, prompt, kwargs):
            if kwargs.get("json_schema_name") == "authority_assessment":
                return ProviderResult(
                    text='{"action_family":"none","mode":"unknown","target":"unknown","confidence":0.5,"reason":"local"}',
                    model="qwen3:8b",
                )
            if kwargs.get("json_schema"):
                return ProviderResult(
                    text='{"primary":"builder","contributors":[],"capabilities":[],"research_required":false,"review_required":true,"review_reason":"review required","expected_artifact":"code","external_action_intent":"none","approval_required":false,"approval_reason":"","routing_reason":"Builder with review."}',
                    model="qwen3:8b",
                )
            if "Begin with exactly one judgment word" in prompt:
                if "post-correction final review" in prompt or "REVISION" in prompt:
                    return ProviderResult(text="HALT\nStill fails final review.", model="qwen3:8b")
                return ProviderResult(text="CORRECT\nFix edge case.", model="qwen3:8b")
            return ProviderResult(text="Builder draft.", model="qwen3:8b")

        with tempfile.TemporaryDirectory() as d:
            rt = self._make_runtime(Path(d), _ScriptedProvider(handler), smart=True)
            try:
                outcome = rt.submit("Build edge-case handler.")
                self.assertEqual(outcome.status, TaskStatus.BLOCKED)
                self.assertEqual(rt.db.get_task(outcome.task_id)["status"], "blocked")
            finally:
                rt.db.close()

    def test_budget_exceeded_marks_task_blocked(self):
        def handler(call_idx, system, prompt, kwargs):
            return ProviderResult(text="ok", model="qwen3:8b", usage={"total_tokens": 500})

        with tempfile.TemporaryDirectory() as d:
            rt = self._make_runtime(Path(d), _ScriptedProvider(handler), smart=False)
            try:
                task_id = rt.enqueue(
                    "Task with strict token budget.",
                    budget=BudgetLimits(max_model_calls=1, max_total_tokens=10),
                )
                with self.assertRaises(BudgetExceeded):
                    rt.resume(task_id)
                task = rt.db.get_task(task_id)
                self.assertEqual(task["status"], "blocked")
                self.assertTrue(task["error"])
            finally:
                rt.db.close()

    def test_provider_failure_marks_failed_and_resume_recovers(self):
        state = {"should_fail": True}

        def handler(call_idx, system, prompt, kwargs):
            if state["should_fail"]:
                raise RuntimeError("Ollama daemon temporarily unavailable")
            return ProviderResult(text="Completed on resume.", model="qwen3:8b")

        with tempfile.TemporaryDirectory() as d:
            rt = self._make_runtime(Path(d), _ScriptedProvider(handler), smart=False)
            try:
                with self.assertRaisesRegex(RuntimeError, "temporarily unavailable"):
                    rt.submit("Run local task with transient failure.")
                task = rt.db.list_tasks(1)[0]
                self.assertEqual(task["status"], "failed")
                self.assertIn("temporarily unavailable", task["error"])

                state["should_fail"] = False
                recovered = rt.resume(task["id"])
                self.assertEqual(recovered.status, TaskStatus.COMPLETED)
                self.assertEqual(rt.db.get_task(task["id"])["status"], "completed")
                self.assertEqual(recovered.final_output, "Completed on resume.")
            finally:
                rt.db.close()

    def test_incomplete_response_marks_failed_and_resume_recovers(self):
        state = {"cut_off": True}

        def handler(call_idx, system, prompt, kwargs):
            if state["cut_off"]:
                raise IncompleteResponseError("truncated local generation", partial_text="halfway done")
            return ProviderResult(text="Full completed answer.", model="qwen3:8b")

        with tempfile.TemporaryDirectory() as d:
            rt = self._make_runtime(Path(d), _ScriptedProvider(handler), smart=False)
            try:
                with self.assertRaises(IncompleteResponseError):
                    rt.submit("Generate complete report.")
                task = rt.db.list_tasks(1)[0]
                self.assertEqual(task["status"], "failed")
                incomplete_runs = [r for r in rt.db.list_runs(task["id"]) if r["phase"].endswith("_incomplete")]
                self.assertEqual(len(incomplete_runs), 1)
                self.assertEqual(incomplete_runs[0]["output"], "halfway done")

                state["cut_off"] = False
                recovered = rt.resume(task["id"])
                self.assertEqual(recovered.status, TaskStatus.COMPLETED)
                self.assertEqual(recovered.final_output, "Full completed answer.")
            finally:
                rt.db.close()


if __name__ == "__main__":
    unittest.main()
