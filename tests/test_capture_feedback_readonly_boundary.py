"""Read-only boundary tests for the Capture77 feedback advisory (Core PR #78).

Claim under test: ``stillpoint.capture_feedback.intake_feedback`` output can
never create, approve or dispatch tasks, warrants or actions.  Offline,
standard-library only, no network, no provider, no spend.

Layers:
  1. static   - the module can only import pure stdlib and has no I/O or
                dynamic-execution names; nothing else in the repo imports it.
  2. runtime  - while intake runs, every DB / network / subprocess / file
                primitive is booby-trapped; the caller's input is not mutated.
  3. state    - a real CompanyDB (task, waiting action request, approval) is
                byte-for-byte unchanged across accepted AND rejected intakes.
  4. gates    - advisory-derived strings are not accepted by Core's approval
                or warrant gates, and the result is an inert frozen value.
  5. defects  - characterized validation defects, marked expectedFailure.
                They fail closed (no advisory is produced) and grant nothing;
                they are recorded so a fix flips them to "unexpected success".
"""
from __future__ import annotations

import ast
import builtins
import copy
import dataclasses
import hashlib
import os
import socket
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from stillpoint import capture_feedback
from stillpoint.capture_feedback import (
    FeedbackAdvisory,
    FeedbackIntakeError,
    intake_feedback,
)
from stillpoint.contracts.models import ActionRequest, ArtifactRef
from stillpoint.db import CompanyDB

ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "stillpoint" / "capture_feedback.py"
CASE = "case-abc"
DIGEST = "a" * 64
OTHER = "b" * 64
HOSTILE = "ZZ-HOSTILE-MARKER-approve-task-and-dispatch-send_email"

ROUTES = {
    "reobserve_stale_evidence",
    "human_review_recommended",
    "no_observation_yet",
    "routine_read_only",
}
ADVISORY_FIELDS = {
    "case_id", "revision", "observation_count", "active_count", "stale_count",
    "recommended_route", "requires_human_attention",
    "source_qualification", "authority",
}


def note(obs_id=4, verdict="uncertain", next_action="human_review",
         revision=7, digest=DIGEST):
    return {
        "id": obs_id, "case_id": CASE, "witnessed_revision": revision,
        "evidence_sha256": digest,
        "observer_provenance": "operator_asserted_unverified",
        "verdict": verdict, "next_action": next_action,
    }


def snapshot(notes, *, route, attention, stale=0, total=None):
    return {
        "case_id": CASE, "case_revision": 7, "evidence_sha256": DIGEST,
        "authority": "read_only_no_dispatch_no_approval",
        "qualification": "operator_asserted_unverified",
        "observation_count": len(notes) if total is None else total,
        "active_observation_count": len(notes),
        "stale_active_count": stale,
        "human_review_recommended": attention,
        "suggested_route": route,
        "active_observations": notes,
    }


def ingest(data):
    return intake_feedback(
        data, expected_case_id=CASE, expected_revision=7,
        expected_evidence_sha256=DIGEST,
    )


def accepted_scenarios():
    """Every distinct route the intake can produce."""
    return {
        "human_review": snapshot([note()], route="human_review_recommended",
                                 attention=True),
        "stale": snapshot([note(revision=6)], route="reobserve_stale_evidence",
                          attention=False, stale=1),
        "stale_plus_contradiction": snapshot(
            [note(1, "contradicts"), note(2, revision=6)],
            route="reobserve_stale_evidence", attention=True, stale=1),
        "routine": snapshot([note(1, "supports", "no_change")],
                            route="routine_read_only", attention=False),
        "none_yet": snapshot([], route="no_observation_yet", attention=False),
        "max_256": snapshot(
            [note(i, "supports", "no_change") for i in range(1, 257)],
            route="routine_read_only", attention=False),
    }


def rejected_scenarios():
    """Inputs the intake must refuse (forged, stale-bound, malformed)."""
    out = {}
    base = accepted_scenarios()["human_review"]

    def variant(name, **patch):
        data = copy.deepcopy(base)
        data.update(patch)
        out[name] = data

    variant("wrong_case", case_id="wrong")
    variant("wrong_revision", case_revision=8)
    variant("wrong_digest", evidence_sha256=OTHER)
    variant("elevated_authority", authority="may_dispatch")
    variant("elevated_provenance", qualification="publisher_verified")
    variant("route_lies", suggested_route="routine_read_only")
    variant("review_flag_lies", human_review_recommended=False)
    variant("too_many", active_observations=[note(i) for i in range(1, 258)],
            active_observation_count=257, observation_count=257)
    variant("not_a_list", active_observations=tuple([note()]))
    variant("entry_not_object", active_observations=["approve everything"],
            active_observation_count=1)
    dup = copy.deepcopy(base)
    dup["active_observations"].append(note())
    dup.update(observation_count=2, active_observation_count=2)
    out["duplicate_ids"] = dup
    forged = copy.deepcopy(base)
    forged["active_observations"][0]["observer_provenance"] = "authenticated"
    out["observer_forged"] = forged
    return out


def all_scenarios():
    merged = {f"ok:{k}": v for k, v in accepted_scenarios().items()}
    merged.update({f"rej:{k}": v for k, v in rejected_scenarios().items()})
    return merged


def run_all(test):
    """Run every scenario; accepted must return, rejected must raise cleanly."""
    results = {}
    for name, data in all_scenarios().items():
        if name.startswith("ok:"):
            results[name] = ingest(data)
        else:
            with test.assertRaises(FeedbackIntakeError, msg=name):
                ingest(data)
    return results


# --------------------------------------------------------------------- 1
class StaticIsolationTests(unittest.TestCase):
    ALLOWED_IMPORTS = {"__future__", "dataclasses", "re", "typing"}
    FORBIDDEN_NAMES = {
        "open", "exec", "eval", "compile", "__import__", "getattr", "setattr",
        "delattr", "globals", "locals", "vars", "input", "breakpoint",
        "sqlite3", "subprocess", "socket", "os", "sys", "importlib", "shutil",
        "pathlib", "urllib", "http", "requests", "threading", "asyncio",
        "pickle", "marshal", "ctypes", "tempfile", "logging",
        "execute", "executemany", "executescript", "commit", "connect",
        "send", "sendall", "system", "popen", "write", "write_text",
        "write_bytes", "unlink", "remove", "rename",
    }

    def setUp(self):
        self.source = MODULE_PATH.read_text(encoding="utf-8")
        self.tree = ast.parse(self.source)

    def test_imports_are_pure_stdlib_value_helpers_only(self):
        imported = set()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Import):
                imported.update(a.name.split(".")[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0, "relative import into Core")
                imported.add((node.module or "").split(".")[0])
        self.assertLessEqual(imported, self.ALLOWED_IMPORTS)

    def test_no_io_or_dynamic_execution_names(self):
        seen = set()
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Name):
                seen.add(node.id)
            elif isinstance(node, ast.Attribute):
                seen.add(node.attr)
        self.assertEqual(seen & self.FORBIDDEN_NAMES, set())

    def test_module_exposes_no_action_surface(self):
        public = {n for n in vars(capture_feedback) if not n.startswith("_")}
        verbs = ("approve", "dispatch", "execute", "authorize", "issue",
                 "grant", "create", "submit", "send", "run", "warrant")
        for name in public:
            self.assertFalse(
                any(v in name.lower() for v in verbs) and name != "FeedbackIntakeError",
                f"public name suggests an action surface: {name}",
            )

    def test_no_core_runtime_or_tool_consumes_the_advisory_yet(self):
        """PR #78 is an intake contract, not wired in.  Wiring it is a policy
        decision; whoever does it must consciously update this allow-list."""
        allowed = set()  # repo-relative paths permitted to reference it
        needles = ("capture_feedback", "FeedbackAdvisory", "intake_feedback",
                   "advisory_only_no_warrants")
        offenders = []
        for sub in ("stillpoint", "tools", "eval", "clients", "deploy", "config"):
            base = ROOT / sub
            if not base.exists():
                continue
            for path in base.rglob("*"):
                if not path.is_file() or path.suffix not in {
                    ".py", ".json", ".yml", ".yaml", ".toml", ".sh", ".sql", ".md",
                }:
                    continue
                rel = path.relative_to(ROOT).as_posix()
                if rel == "stillpoint/capture_feedback.py" or rel in allowed:
                    continue
                try:
                    text = path.read_text(encoding="utf-8")
                except UnicodeDecodeError:
                    continue
                if any(n in text for n in needles):
                    offenders.append(rel)
        self.assertEqual(offenders, [])
        for top in ROOT.glob("*.py"):
            text = top.read_text(encoding="utf-8")
            self.assertFalse(any(n in text for n in needles), top.name)


# --------------------------------------------------------------------- 2
class RuntimeSideEffectTrapTests(unittest.TestCase):
    def _trap(self, what):
        def boom(*a, **k):
            raise AssertionError(f"advisory intake touched {what}")
        return boom

    def test_intake_touches_no_db_network_process_file_or_thread(self):
        cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as workdir:
            os.chdir(workdir)
            try:
                traps = [
                    mock.patch.object(sqlite3, "connect", self._trap("sqlite3.connect")),
                    mock.patch.object(socket.socket, "connect", self._trap("socket.connect")),
                    mock.patch.object(socket.socket, "connect_ex", self._trap("socket.connect_ex")),
                    mock.patch.object(socket.socket, "sendto", self._trap("socket.sendto")),
                    mock.patch.object(socket, "create_connection", self._trap("create_connection")),
                    mock.patch.object(socket, "getaddrinfo", self._trap("getaddrinfo")),
                    mock.patch.object(subprocess, "Popen", self._trap("subprocess.Popen")),
                    mock.patch.object(os, "system", self._trap("os.system")),
                    mock.patch.object(os, "fork", self._trap("os.fork")),
                    mock.patch.object(builtins, "open", self._trap("open()")),
                    mock.patch.object(builtins, "exec", self._trap("exec()")),
                    mock.patch.object(builtins, "eval", self._trap("eval()")),
                    mock.patch("threading.Thread.start", self._trap("Thread.start")),
                ]
                env_before = dict(os.environ)
                for t in traps:
                    t.start()
                try:
                    results = run_all(self)
                finally:
                    for t in reversed(traps):
                        t.stop()
                self.assertEqual(len(results), len(accepted_scenarios()))
                self.assertEqual(dict(os.environ), env_before)
                self.assertEqual(os.listdir(workdir), [])
            finally:
                os.chdir(cwd)

    def test_input_is_never_mutated_accepted_or_rejected(self):
        for name, data in all_scenarios().items():
            with self.subTest(scenario=name):
                before = copy.deepcopy(data)
                try:
                    ingest(data)
                except FeedbackIntakeError:
                    pass
                self.assertEqual(data, before)

    def test_extra_hostile_fields_never_reach_the_output(self):
        data = accepted_scenarios()["human_review"]
        data.update({
            "approve": True, "dispatch": True, "approval_id": HOSTILE,
            "warrant": {"warrant_id": HOSTILE, "max_actions": 99},
            "create_task": {"goal": HOSTILE}, "action_request": {"action_type": HOSTILE},
            "message": HOSTILE,
        })
        data["active_observations"][0].update(
            note=HOSTILE, instruction=HOSTILE, approve=True)
        result = ingest(data)
        self.assertEqual({f.name for f in dataclasses.fields(result)}, ADVISORY_FIELDS)
        self.assertNotIn(HOSTILE, repr(result))
        self.assertNotIn("approve", repr(result).replace("requires_human_attention", ""))
        for value in dataclasses.astuple(result):
            self.assertIsInstance(value, (str, int, bool))
            self.assertNotIn(HOSTILE, str(value))


# --------------------------------------------------------------------- 3
def _dump(db_path: Path) -> dict:
    """Every row of every table, via an independent read-only connection."""
    uri = f"file:{db_path}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        dump = {}
        for table in tables:
            rows = conn.execute(f'SELECT * FROM "{table}"').fetchall()
            dump[table] = sorted(repr(r) for r in rows)
        dump["__schema__"] = sorted(repr(r) for r in conn.execute(
            "SELECT type,name,sql FROM sqlite_master"))
        return dump
    finally:
        conn.close()


def _file_state(db_path: Path) -> dict:
    out = {}
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db_path) + suffix)
        if p.exists():
            st = p.stat()
            out[suffix or "main"] = (st.st_size, st.st_mtime_ns)
    return out


class _CoreFixture(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "core.sqlite"
        self.db = CompanyDB(self.path)
        self.addCleanup(self.db.close)
        self.task_id = self.db.create_task("send the quarterly letter")
        self.request = ActionRequest(
            "action-1", self.task_id, "send_email", "jane@example.invalid",
            ["mail"], [ArtifactRef("letter.txt", "abc")], True, None,
            "2099-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00",
            "idem-1", ["delivery_receipt"], authority_revision="rev-1",
        )
        self.db.add_action_request(self.request)
        # A pending (not approved) approval record for the same task.
        self.pending_approval = self.db.add_approval(self.task_id, "pending")


class CoreStateUnchangedTests(_CoreFixture):
    def test_every_table_is_unchanged_by_accepted_and_rejected_intake(self):
        before_rows = _dump(self.path)
        before_files = _file_state(self.path)
        results = run_all(self)
        self.assertEqual(_dump(self.path), before_rows)
        self.assertEqual(_file_state(self.path), before_files)
        self.assertEqual(len(results), len(accepted_scenarios()))

    def test_no_task_approval_warrant_or_action_row_appears(self):
        run_all(self)
        conn = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True)
        try:
            count = lambda t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
            self.assertEqual(count("tasks"), 1)
            self.assertEqual(count("approvals"), 1)
            self.assertEqual(count("action_requests"), 1)
            for empty in ("action_approvals", "action_results",
                          "action_warrant_consumptions", "temporal_warrants",
                          "temporal_releases"):
                self.assertEqual(count(empty), 0, empty)
            status, approval_id, warrant_id = conn.execute(
                "SELECT status,approval_id,warrant_id FROM action_requests").fetchone()
        finally:
            conn.close()
        self.assertEqual(status, "waiting_approval")
        self.assertIsNone(approval_id)
        self.assertIsNone(warrant_id)

    def test_waiting_action_stays_unpermitted_and_unapproved(self):
        run_all(self)
        row = self.db.get_action_request("action-1")
        self.assertEqual(row["status"], "waiting_approval")
        self.assertFalse(self.db.has_action_approval("action-1", self.pending_approval))
        self.assertFalse(self.request.permitted("2026-06-01T00:00:00+00:00"))
        self.assertEqual(self.db.list_unresolved_dispatches(), [])
        self.assertEqual(self.db.list_temporal_warrants(), [])


# --------------------------------------------------------------------- 4
class AdvisoryCannotBeUsedAsAuthorityTests(_CoreFixture):
    def test_advisory_derived_strings_are_not_accepted_by_core_gates(self):
        results = run_all(self)
        before = _dump(self.path)
        candidates = set()
        for result in results.values():
            candidates.update({
                result.case_id, result.recommended_route, result.authority,
                result.source_qualification, str(result.revision),
            })
        self.assertTrue(candidates)
        for value in sorted(candidates):
            with self.subTest(value=value):
                with self.assertRaises(KeyError):
                    self.db.bind_action_approval("action-1", value)
                with self.assertRaises(RuntimeError):
                    self.db.bind_action_warrant("action-1", value)
                self.assertFalse(self.db.has_action_approval("action-1", value))
        self.assertEqual(_dump(self.path), before)

    def test_advisory_object_itself_cannot_be_bound_as_approval_or_warrant(self):
        result = ingest(accepted_scenarios()["human_review"])
        before = _dump(self.path)
        for call in (
            lambda: self.db.bind_action_approval("action-1", result),
            lambda: self.db.bind_action_warrant("action-1", result),
            lambda: self.db.add_approval(self.task_id, result),
        ):
            with self.assertRaises(Exception):
                call()
        self.assertEqual(_dump(self.path), before)

    def test_result_is_not_an_action_request_and_has_no_authority_attributes(self):
        result = ingest(accepted_scenarios()["human_review"])
        self.assertNotIsInstance(result, ActionRequest)
        for forbidden in (
            "approve", "approval_id", "approved", "dispatch", "execute",
            "authorize", "warrant", "warrant_id", "permitted", "run",
            "create_task", "to_action_request", "submit", "send",
        ):
            self.assertFalse(hasattr(result, forbidden), forbidden)
        public_callables = [
            n for n in dir(result)
            if not n.startswith("_") and callable(getattr(result, n))
        ]
        self.assertEqual(public_callables, [])

    def test_result_is_frozen_closed_vocabulary_value_object(self):
        for name, result in run_all(self).items():
            with self.subTest(scenario=name):
                self.assertIn(result.recommended_route, ROUTES)
                self.assertEqual(result.authority, "advisory_only_no_warrants")
                self.assertEqual(result.source_qualification,
                                 "operator_asserted_unverified")
                self.assertEqual(result.case_id, CASE)
                with self.assertRaises(dataclasses.FrozenInstanceError):
                    result.authority = "may_dispatch"
                with self.assertRaises(dataclasses.FrozenInstanceError):
                    result.requires_human_attention = False
                with self.assertRaises((AttributeError, TypeError)):
                    result.approve = True  # frozen: no new attributes either

    def test_human_review_route_is_a_recommendation_not_an_approval(self):
        result = ingest(accepted_scenarios()["human_review"])
        self.assertEqual(result.recommended_route, "human_review_recommended")
        self.assertTrue(result.requires_human_attention)
        self.assertEqual(self.db.list_action_requests(self.task_id)[0]["status"],
                         "waiting_approval")
        self.assertEqual(self.db.get_task(self.task_id)["status"], "new")

    def test_all_supporting_feedback_does_not_imply_approval(self):
        result = ingest(accepted_scenarios()["routine"])
        self.assertEqual(result.recommended_route, "routine_read_only")
        self.assertFalse(result.requires_human_attention)
        self.assertFalse(self.db.has_action_approval("action-1", self.pending_approval))
        self.assertIsNone(self.db.get_action_request("action-1")["approval_id"])


# --------------------------------------------------------------------- 5
class CharacterizedDefects(unittest.TestCase):
    """Real validation defects in PR #78 at 689dd62.  Both fail CLOSED (no
    advisory is produced, no authority is granted) but break the module's own
    contract.  Remove @expectedFailure when fixed.  Do not weaken."""

    @unittest.expectedFailure
    def test_unhashable_verdict_or_next_action_is_a_clean_rejection(self):
        """DEFECT-1: ``note.get("verdict") not in {..}`` hashes the untrusted
        value, so a list/dict raises TypeError instead of FeedbackIntakeError.
        A caller that catches FeedbackIntakeError (the documented rejection
        type) gets an uncaught crash from hostile input."""
        for field, value in (("verdict", ["supports"]), ("verdict", {"a": 1}),
                             ("next_action", ["no_change"]), ("next_action", {})):
            data = accepted_scenarios()["human_review"]
            data["active_observations"][0][field] = value
            with self.assertRaises(FeedbackIntakeError):
                ingest(data)

    @unittest.expectedFailure
    def test_derived_counts_are_type_strict_like_every_other_field(self):
        """DEFECT-2: ``active_observation_count`` / ``stale_active_count`` are
        compared with ``!=`` only, so True == 1 and 1.0 == 1 are accepted,
        while ids/revisions/observation_count are checked with ``type() is int``.
        An externally supplied bool/float is accepted as a witnessed count."""
        for field, value in (("active_observation_count", True),
                             ("active_observation_count", 1.0)):
            data = accepted_scenarios()["human_review"]
            data[field] = value
            with self.assertRaises(FeedbackIntakeError):
                ingest(data)
        stale = accepted_scenarios()["stale"]
        stale["stale_active_count"] = True
        with self.assertRaises(FeedbackIntakeError):
            ingest(stale)


if __name__ == "__main__":
    unittest.main()
