import hashlib
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from stillpoint.db import CompanyDB
from stillpoint.supervisor import SupervisorConfig, _runtime, execute_targeted_research
from stillpoint.supervisor_service import targeted_execution_status
from stillpoint.workers import (
    DurableWorkerCoordinator, LeaseBusy, LeaseLost, TaskNotClaimable,
)


class TargetedResearchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.config = SupervisorConfig(root=self.root, start_office_workers=False)
        self.env = patch.dict(os.environ, {"STILLPOINT_SMART_ROUTING": "0"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.runtime = _runtime(self.config)
        self.addCleanup(self.runtime.db.close)
        self.evidence = self.root / "evidence.txt"
        self.evidence.write_text("Synthetic source for a bounded local research task", encoding="utf-8")

    def new_task(self):
        task_id = self.runtime.enqueue(
            "Prepare an evidence packet with citations from the attached local evidence.",
            evidence=[(str(self.evidence), hashlib.sha256(self.evidence.read_bytes()).hexdigest())],
        )
        self.assertEqual(self.runtime.orchestra_triage(task_id)["primary"], "research")
        return task_id

    def test_named_task_only_and_durable_proof(self):
        target = self.new_task()
        unrelated = self.new_task()
        out = execute_targeted_research(self.config, target)
        self.assertEqual(out["status"], "completed")
        self.assertEqual(out["primary"], "research")
        self.assertEqual(out["lease_generation"], 1)
        self.assertEqual(self.runtime.db.get_task(unrelated)["status"], "running")
        self.assertEqual(self.runtime.db.list_artifacts(unrelated), [])
        self.assertEqual(self.runtime.db.list_action_requests(target), [])
        with self.assertRaises(TaskNotClaimable):
            execute_targeted_research(self.config, target)
        proof = targeted_execution_status(self.root, target)
        self.assertEqual(proof["task_id"], target)
        self.assertEqual(len(proof["attempts"]), 1)
        self.assertEqual(proof["attempts"][0]["attempt_id"], out["attempt_id"])
        self.assertEqual(proof["attempts"][0]["outcome"], "succeeded")
        coordinator = DurableWorkerCoordinator(self.runtime.db)
        self.assertEqual(coordinator.get_lease(target).state, "released")
        self.assertEqual([r["event_type"] for r in coordinator.list_lease_events(target)],
                         ["acquired", "released"])

    def test_claim_contention_and_expiry_takeover(self):
        target = self.new_task()
        coordinator = DurableWorkerCoordinator(self.runtime.db)
        blocker_id = coordinator.register_worker(role="research")
        blocker = coordinator.claim_task(target, worker_id=blocker_id)
        with self.assertRaises(LeaseBusy):
            execute_targeted_research(self.config, target)
        self.assertEqual(targeted_execution_status(self.root, target)["attempts"], [])
        coordinator.release_lease(blocker)

        expired = coordinator.claim_task(
            target, worker_id=blocker_id, ttl_seconds=10, now_iso="2020-01-01T00:00:00+00:00",
        )
        completed = execute_targeted_research(self.config, target)
        self.assertEqual(completed["lease_generation"], expired.generation + 1)
        with self.assertRaises(LeaseLost):
            coordinator.assert_lease(expired)
        self.assertIn("expired_takeover", [r["event_type"] for r in coordinator.list_lease_events(target)])

    def test_generation_lost_during_provider_has_no_result_write_or_replay(self):
        target = self.new_task()
        provider = self.runtime.raw_provider
        original_generate = provider.generate

        def replace_claim(**kwargs):
            # Independent connection supersedes the old lease at a logical
            # future time. No sleeps, raw SQL edits, or external provider.
            db = CompanyDB(self.runtime.db.path)
            try:
                coordinator = DurableWorkerCoordinator(db)
                previous = coordinator.get_lease(target)
                worker = coordinator.register_worker(role="research")
                replacement = coordinator.claim_task(
                    target, worker_id=worker,
                    now_iso=(datetime.fromisoformat(previous.expires_at) + timedelta(seconds=1)).isoformat(),
                )
                self.assertEqual(replacement.generation, previous.generation + 1)
                self.assertEqual(coordinator.get_lease(target).worker_id, worker)
            finally:
                db.close()
            return original_generate(**kwargs)

        with patch("stillpoint.supervisor._runtime", return_value=self.runtime),              patch.object(provider, "generate", side_effect=replace_claim):
            with self.assertRaises(LeaseLost):
                execute_targeted_research(self.config, target)
        db = CompanyDB(self.root / "state" / "company.sqlite")
        self.addCleanup(db.close)
        self.assertEqual(db.get_task(target)["status"], "running")
        self.assertIsNone(db.get_task(target)["final_output"])
        self.assertEqual(db.list_artifacts(target), [])
        self.assertEqual(db.list_runs(target), [])
        proof = targeted_execution_status(self.root, target)
        self.assertEqual(proof["attempts"][0]["outcome"], "lease_lost")

    def test_restricted_plan_and_non_mock_are_refused(self):
        target = self.new_task()
        plan = self.runtime.plan_task(target).to_dict()
        plan["restricted_actions"] = ["send_email"]
        self.runtime.db.set_plan(target, plan)
        with self.assertRaisesRegex(ValueError, "exceeds local research scope"):
            execute_targeted_research(self.config, target)
        self.assertEqual(targeted_execution_status(self.root, target)["attempts"], [])
        unopened = self.root / "unused"
        with self.assertRaisesRegex(ValueError, "requires the mock provider"):
            execute_targeted_research(SupervisorConfig(root=unopened, provider_name="xai"), target)
        self.assertFalse(unopened.exists())


if __name__ == "__main__":
    unittest.main()
